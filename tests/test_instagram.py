from __future__ import annotations

import json
import random
import subprocess
from pathlib import Path

import pytest

from vta import instagram as ig
from vta.acquire import queue_seen_key
from vta.config import Settings


def test_load_links_ignores_comments_and_blanks(tmp_path: Path):
    path = tmp_path / "profiles.txt"
    path.write_text("# header\n\nhttps://example.com/a\nhttps://example.com/b\n", encoding="utf-8")
    assert ig.load_profile_links(path) == ["https://example.com/a", "https://example.com/b"]
    assert ig.load_backup_links(tmp_path / "missing.txt") == []


def test_seen_key_is_stable_and_uses_url():
    a = ig.instagram_seen_key("  https://example.com/r/1  ", "title")
    b = ig.instagram_seen_key("https://example.com/r/1")
    assert a == b
    assert a.startswith("ig:")
    assert a != ig.instagram_seen_key("https://example.com/r/2")


def _fake_subprocess(stdout: str):
    def run(*args, **kwargs):
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout=stdout.encode(), stderr=b"")

    return run


def test_list_profile_reels_parses_entries(settings, tmp_path, monkeypatch):
    payload = (
        '{"id":"1","title":"Katha episode","duration":45,"url":"https://www.instagram.com/reel/1/"}\n'
        '{"id":"2","title":"Dance","duration":90,"url":"https://www.instagram.com/reel/2/"}\n'
    )
    monkeypatch.setattr(subprocess, "run", _fake_subprocess(payload))
    reels = ig.list_profile_reels("https://www.instagram.com/p/", env={}, limit=10)
    assert [r.source_id for r in reels] == ["1", "2"]
    assert reels[0].duration_hint == 45
    assert reels[1].duration_hint == 90


def test_candidates_do_not_filter_by_duration(settings, monkeypatch):
    reels = [
        ig.SourceItem(key="ig:long", kind="profile", url="u1", page_url="u1", label="long", duration_hint=90),
        ig.SourceItem(key="ig:dance", kind="profile", url="u2", page_url="u2", label="dance", duration_hint=30),
        ig.SourceItem(key="ig:katha", kind="profile", url="u3", page_url="u3", label="katha maharaj", duration_hint=30),
    ]

    def fake_list(profile, *args, **kwargs):
        return list(reels)

    monkeypatch.setattr(ig, "list_profile_reels", fake_list)
    candidates = ig.instagram_candidates(
        [],
        profiles=["https://www.instagram.com/p/"],
        backup_links=["https://www.instagram.com/reel/backup/"],
        env={},
        rng=random.Random(1),
    )
    assert {c.key for c in candidates if c.kind == "profile"} == {"ig:long", "ig:dance", "ig:katha"}
    assert any(c.kind == "backup" for c in candidates)


def test_candidates_skip_seen_reels(monkeypatch):
    reel = ig.SourceItem(key="ig:seen", kind="profile", url="u", page_url="u", label="katha", duration_hint=20)
    monkeypatch.setattr(ig, "list_profile_reels", lambda *a, **k: [reel])
    candidates = ig.instagram_candidates(["ig:seen"], profiles=["p"], env={})
    assert candidates == []


def test_candidates_fall_back_to_backups_when_profile_empty(monkeypatch):
    monkeypatch.setattr(ig, "list_profile_reels", lambda *a, **k: [])
    backup = "https://www.instagram.com/reel/backup/"
    candidates = ig.instagram_candidates([], profiles=["p"], backup_links=[backup], env={})
    assert len(candidates) == 1
    assert candidates[0].kind == "backup"
    assert candidates[0].key == queue_seen_key(backup)


def test_random_profile_choice_uses_one_profile(monkeypatch):
    calls = []

    def fake_list(profile, *args, **kwargs):
        calls.append(profile)
        return [
            ig.SourceItem(
                key=f"ig:{profile}",
                kind="profile",
                url=f"https://{profile}",
                page_url=f"https://{profile}",
                label="katha",
                duration_hint=20,
            )
        ]

    monkeypatch.setattr(ig, "list_profile_reels", fake_list)
    profiles = ["a", "b", "c"]
    candidates = ig.instagram_candidates([], profiles=profiles, env={}, rng=random.Random(0))
    assert len(calls) == 1
    assert calls[0] in profiles
    assert candidates[0].kind == "profile"


def test_backup_links_stay_in_candidates_after_profile_limit(monkeypatch):
    reels = [
        ig.SourceItem(
            key=f"ig:{n}",
            kind="profile",
            url=f"https://www.instagram.com/reel/{n}/",
            page_url=f"https://www.instagram.com/reel/{n}/",
            label=f"reel {n}",
        )
        for n in range(3)
    ]
    monkeypatch.setattr(ig, "list_profile_reels", lambda *a, **k: list(reels))
    backup = "https://www.instagram.com/reel/backup/"
    candidates = ig.instagram_candidates(
        [],
        profiles=["https://www.instagram.com/p/"],
        backup_links=[backup],
        env={},
        max_candidates=2,
    )
    assert [c.kind for c in candidates] == ["profile", "profile", "backup"]
    assert candidates[-1].key == queue_seen_key(backup)
