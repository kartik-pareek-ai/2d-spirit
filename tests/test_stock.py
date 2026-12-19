from datetime import date, timedelta

import pytest

from vta.stock import (
    PEXELS_SEARCH_URL,
    PIXABAY_VIDEOS_URL,
    StockError,
    fetch_pexels,
    fetch_pixabay,
    filter_candidates,
    parse_pexels,
    parse_pixabay,
    rank_candidates,
    stock_candidates,
)


class FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


def _pexels_file(link, width, height, quality="hd"):
    return {
        "id": abs(hash(link)) % 100000,
        "quality": quality,
        "file_type": "video/mp4",
        "width": width,
        "height": height,
        "link": link,
    }


def _pexels_payload():
    return {
        "videos": [
            {
                "id": 101,
                "duration": 32,
                "url": "https://www.pexels.com/video/city-101/",
                "user": {"name": "Asha"},
                "video_files": [
                    _pexels_file("https://cdn.example/360.mp4", 360, 640, "sd"),
                    _pexels_file("https://cdn.example/portrait-hd.mp4", 1080, 1920),
                    _pexels_file("https://cdn.example/landscape-4k.mp4", 3840, 2160),
                    {"file_type": "video/webm", "width": 1080, "height": 1920, "link": "https://cdn.example/x.webm"},
                ],
            },
            {
                "id": 102,
                "duration": 3,
                "url": "https://www.pexels.com/video/too-short-102/",
                "user": {"name": "Short"},
                "video_files": [_pexels_file("https://cdn.example/short.mp4", 1080, 1920)],
            },
            {
                "id": 103,
                "duration": 40,
                "url": "https://www.pexels.com/video/no-files-103/",
                "user": {"name": "None"},
                "video_files": [{"file_type": "video/webm", "width": 1080, "height": 1920, "link": "x"}],
            },
        ]
    }


def test_parse_pexels_picks_best_portrait_file_and_skips_bad_entries():
    items = parse_pexels(_pexels_payload(), "rainy street")
    assert len(items) == 1
    item = items[0]
    assert item.key == "pexels:101"
    assert item.kind == "stock"
    assert item.download_url == "https://cdn.example/portrait-hd.mp4"
    assert item.page_url == "https://www.pexels.com/video/city-101/"
    assert item.duration_hint == 32.0
    assert item.width == 1080 and item.height == 1920
    assert item.portrait is True
    assert item.credit == "Video by Asha on Pexels"
    assert item.query == "rainy street"


def test_parse_pexels_handles_empty_or_invalid_payload():
    assert parse_pexels({}, "x") == []
    assert parse_pexels({"videos": "nope"}, "x") == []
    assert parse_pexels(None, "x") == []


def _pixabay_payload():
    return {
        "hits": [
            {
                "id": 501,
                "duration": 28,
                "pageURL": "https://pixabay.com/videos/id-501/",
                "user": "Ravi",
                "videos": {
                    "large": {"url": "", "width": 1080, "height": 1920, "size": 0},
                    "medium": {"url": "https://cdn.pixabay.example/medium.mp4", "width": 1080, "height": 1920, "size": 1234},
                    "small": {"url": "https://cdn.pixabay.example/small.mp4", "width": 540, "height": 960, "size": 500},
                },
            },
            {
                "id": 502,
                "duration": 4,
                "pageURL": "https://pixabay.com/videos/id-502/",
                "user": "TooShort",
                "videos": {"medium": {"url": "https://cdn.pixabay.example/short.mp4", "width": 1080, "height": 1920, "size": 10}},
            },
            {
                "id": 503,
                "duration": 20,
                "pageURL": "https://pixabay.com/videos/id-503/",
                "user": "Empty",
                "videos": {"large": {"url": "", "width": 1080, "height": 1920, "size": 0}},
            },
        ]
    }


def test_parse_pixabay_picks_usable_rendition_and_skips_empty_urls():
    items = parse_pixabay(_pixabay_payload(), "autumn leaves")
    assert len(items) == 1
    item = items[0]
    assert item.key == "pixabay:501"
    assert item.download_url == "https://cdn.pixabay.example/medium.mp4"
    assert item.width == 1080 and item.height == 1920
    assert item.portrait is True
    assert item.credit == "Video by Ravi on Pixabay"
    assert item.query == "autumn leaves"


def test_filter_candidates_removes_seen_and_duplicates():
    items = parse_pexels(_pexels_payload(), "q") + parse_pixabay(_pixabay_payload(), "q")
    assert len(filter_candidates(items, [])) == 2
    remaining = filter_candidates(items, ["pexels:101"])
    assert [c.key for c in remaining] == ["pixabay:501"]
    assert len(filter_candidates(items + items, [])) == 2


def test_rank_candidates_prefers_portrait_and_hd():
    landscape, portrait = parse_pexels(
        {
            "videos": [
                {
                    "id": 1,
                    "duration": 30,
                    "url": "https://pexels.example/1",
                    "user": {"name": "A"},
                    "video_files": [_pexels_file("https://cdn.example/l.mp4", 1920, 1080)],
                },
                {
                    "id": 2,
                    "duration": 30,
                    "url": "https://pexels.example/2",
                    "user": {"name": "B"},
                    "video_files": [_pexels_file("https://cdn.example/p.mp4", 1080, 1920)],
                },
            ]
        },
        "q",
    )
    ranked = rank_candidates([landscape, portrait])
    assert [c.key for c in ranked] == ["pexels:2", "pexels:1"]


def test_fetch_pexels_sends_auth_header_and_query(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(_pexels_payload())

    items = fetch_pexels("secret-pexels", "rainy street", http_get=fake_get)
    assert len(items) == 1
    url, kwargs = calls[0]
    assert url == PEXELS_SEARCH_URL
    assert kwargs["headers"]["Authorization"] == "secret-pexels"
    assert kwargs["params"]["query"] == "rainy street"
    assert kwargs["params"]["orientation"] == "portrait"


def test_fetch_pixabay_sends_key_and_query():
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(_pixabay_payload())

    items = fetch_pixabay("secret-pixabay", "autumn leaves", http_get=fake_get)
    assert len(items) == 1
    url, kwargs = calls[0]
    assert url == PIXABAY_VIDEOS_URL
    assert kwargs["params"]["key"] == "secret-pixabay"
    assert kwargs["params"]["q"] == "autumn leaves"


def test_stock_candidates_uses_keys_dedupes_and_ranks():
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if url == PEXELS_SEARCH_URL:
            if "secret-pexels" not in kwargs["headers"].get("Authorization", ""):
                raise AssertionError("missing Pexels key")
            return FakeResponse(_pexels_payload())
        if kwargs["params"].get("key") != "secret-pixabay":
            raise AssertionError("missing Pixabay key")
        return FakeResponse(_pixabay_payload())

    candidates = stock_candidates(
        ["pexels:101"],
        day=date(2026, 12, 19),
        pexels_key="secret-pexels",
        pixabay_key="secret-pixabay",
        env={},
        http_get=fake_get,
        max_candidates=5,
    )
    assert [c.key for c in candidates] == ["pixabay:501"]
    assert any(url == PEXELS_SEARCH_URL for url, _ in calls)
    assert any(url == PIXABAY_VIDEOS_URL for url, _ in calls)


def test_stock_candidates_tolerates_one_provider_failure():
    def fake_get(url, **kwargs):
        if url == PEXELS_SEARCH_URL:
            raise RuntimeError("pexels down")
        return FakeResponse(_pixabay_payload())

    candidates = stock_candidates(
        [], day=date(2026, 12, 19), pexels_key="p", pixabay_key="x", env={}, http_get=fake_get
    )
    assert any(c.key == "pixabay:501" for c in candidates)


def test_stock_candidates_all_seen_raises():
    with pytest.raises(StockError, match="No unseen"):
        stock_candidates(
            ["pexels:101", "pixabay:501"],
            pexels_key="p",
            pixabay_key="x",
            env={},
            http_get=lambda url, **kwargs: FakeResponse(
                _pexels_payload() if url == PEXELS_SEARCH_URL else _pixabay_payload()
            ),
        )


def test_stock_candidates_requires_at_least_one_key():
    with pytest.raises(StockError, match="PEXELS_API_KEY"):
        stock_candidates([], env={}, http_get=lambda *a, **k: FakeResponse({}))


def test_stock_queries_rotate_by_day():
    def fake_get(url, **kwargs):
        query = kwargs["params"].get("query") or kwargs["params"].get("q")
        item = {
            "videos": [
                {
                    "id": abs(hash(query)) % 100000,
                    "duration": 20,
                    "url": "https://pexels.example/v",
                    "user": {"name": "A"},
                    "video_files": [_pexels_file(f"https://cdn.example/{abs(hash(query))}.mp4", 1080, 1920)],
                }
            ]
        }
        return FakeResponse(item if url == PEXELS_SEARCH_URL else {"hits": []})

    day1 = date(2026, 1, 1)
    q1 = stock_candidates([], day=day1, pexels_key="p", env={}, http_get=fake_get, max_queries=1)[0].query
    q2 = stock_candidates([], day=day1 + timedelta(days=1), pexels_key="p", env={}, http_get=fake_get, max_queries=1)[0].query
    assert q1 != q2
