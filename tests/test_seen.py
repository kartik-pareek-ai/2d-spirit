import json
from pathlib import Path

import pytest

from vta.acquire import queue_seen_key
from vta.seen import SeenStore


def test_missing_file_loads_empty(tmp_path: Path):
    store = SeenStore(tmp_path / "seen.json")
    assert len(store) == 0
    assert "pexels:1" not in store


def test_add_save_reload_and_dedupe(tmp_path: Path):
    path = tmp_path / "state" / "seen.json"
    store = SeenStore(path)
    assert store.add("pexels:1") is True
    assert store.add("pexels:1") is False
    assert store.add("pixabay:2") is True
    store.save()

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["keys"] == ["pexels:1", "pixabay:2"]
    assert raw["updated_at"]

    again = SeenStore(path)
    assert "pexels:1" in again
    assert "pixabay:2" in again
    assert again.add("pexels:1") is False
    assert len(again) == 2


def test_corrupt_seen_file_raises(tmp_path: Path):
    path = tmp_path / "seen.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot read seen"):
        SeenStore(path)


def test_non_list_keys_raises(tmp_path: Path):
    path = tmp_path / "seen.json"
    path.write_text('{"keys": "pexels:1"}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-list"):
        SeenStore(path)


def test_queue_seen_key_is_stable_and_normalized():
    a = queue_seen_key("  https://example.com/v/123  ")
    b = queue_seen_key("https://example.com/v/123")
    c = queue_seen_key("https://example.com/v/124")
    assert a == b
    assert a.startswith("url:")
    assert a != c
    assert len(a) == len("url:") + 16
