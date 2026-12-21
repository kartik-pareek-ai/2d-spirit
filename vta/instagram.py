"""Automatic Instagram reel sourcing for Moksh Mode.

This module lists reels from public Instagram profiles using yt-dlp and cookies,
then picks unseen candidates. It does not touch style/model/upload logic.
"""

from __future__ import annotations

import json
import logging
import os
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

from .acquire import SourceItem, _ytdlp_common, queue_seen_key, sanitize_text

log = logging.getLogger("vta.instagram")


def _profile_username(profile_url: str) -> str:
    """Extract the username from an Instagram profile URL."""
    from urllib.parse import urlsplit

    path = urlsplit(str(profile_url or "")).path.strip("/")
    if not path:
        return ""
    return path.split("/")[0].strip("@")


def load_profile_links(path: str | Path | None) -> list[str]:
    """Read profile URLs from a text file, ignoring blanks/comments."""
    if not path:
        return []
    file_path = Path(path)
    if not file_path.exists():
        return []
    result: list[str] = []
    for raw in file_path.read_text(encoding="utf-8").splitlines():
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        result.append(value)
    return result


def load_backup_links(path: str | Path | None) -> list[str]:
    """Read backup reel URLs from a text file, ignoring blanks/comments."""
    if not path:
        return []
    file_path = Path(path)
    if not file_path.exists():
        return []
    result: list[str] = []
    for raw in file_path.read_text(encoding="utf-8").splitlines():
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        result.append(value)
    return result


def instagram_seen_key(url: str, title: str = "") -> str:
    """Stable id from a reel URL (and optional title)."""
    import hashlib

    base = (url or "").strip() or (title or "").strip()
    digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]
    return f"ig:{digest}"


# Aliases for callers that use other names.
profile_seen_key = instagram_seen_key
instagram_reel_seen_key = instagram_seen_key
stable_source_id = instagram_seen_key


def _duration(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return result if result > 0 else 0.0


def list_profile_reels(
    profile_url: str,
    *,
    env: Mapping[str, str] | None = None,
    limit: int = 50,
    timeout: int | None = None,
    workdir: str | Path | None = None,
) -> list[SourceItem]:
    """List reels from one Instagram profile using yt-dlp and cookies.

    Returns an empty list when cookies are missing or yt-dlp fails. This lets
    the pipeline fall back to backup links instead of failing the whole run.
    """
    source_env = os.environ if env is None else env
    timeout = timeout or int(str(source_env.get("YTDLP_TIMEOUT", "1800") or "1800"))
    own_workdir = workdir is None
    if workdir is None:
        workdir = Path(tempfile.mkdtemp(prefix="vta-ig-profile-"))
    else:
        workdir = Path(workdir)
        workdir.mkdir(parents=True, exist_ok=True)

    try:
        common = _ytdlp_common(workdir, source_env)
        args = common + [
            "--flat-playlist",
            "--dump-json",
            "--playlist-end",
            str(max(1, int(limit))),
            "--skip-download",
            str(profile_url),
        ]
        cmd = [sys.executable, "-m", "yt_dlp", *args]
        completed = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        if completed.returncode != 0:
            stderr = completed.stderr.decode("utf-8", errors="replace").strip()
            log.warning(
                "Could not list Instagram profile %s: %s",
                profile_url,
                sanitize_text((stderr or "yt-dlp failed")[-300:]),
            )
            return []

        reels: list[SourceItem] = []
        for raw_line in completed.stdout.decode("utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue

            url = (
                str(entry.get("url") or "").strip()
                or str(entry.get("webpage_url") or "").strip()
                or str(entry.get("original_url") or "").strip()
            )
            if not url and entry.get("id"):
                url = f"https://www.instagram.com/reel/{entry['id']}/"
            if not url:
                continue

            title = str(
                entry.get("title")
                or entry.get("fulltitle")
                or entry.get("description")
                or ""
            ).strip()
            description = str(entry.get("description") or entry.get("fulltitle") or title or "").strip()
            duration = _duration(entry.get("duration"))
            reel_id = str(entry.get("id") or "").strip()
            username = _profile_username(profile_url)
            reels.append(
                SourceItem(
                    key=instagram_seen_key(url, title),
                    kind="profile",
                    url=url,
                    page_url=url,
                    download_url=url,
                    credit=f"Credit: @{username}" if username else "Credit: Instagram profile",
                    title=title,
                    description=description,
                    query="instagram profile",
                    source_id=reel_id or url,
                    label=title or profile_url,
                    duration_hint=duration,
                )
            )
        return reels
    except Exception as exc:  # never let profile listing kill the run
        log.warning("Instagram profile listing crashed for %s: %s", profile_url, exc)
        return []
    finally:
        if own_workdir:
            shutil.rmtree(workdir, ignore_errors=True)


PERSONAL_VIDEO_KEYWORDS = (
    "vlog",
    "personal",
    "day in my life",
    "behind the scenes",
    "my life",
    "real life",
    "normal footage",
)


def is_personal_video(text: str | None) -> bool:
    """True when a reel looks like a personal/vlog/real-life video."""
    lowered = str(text or "").strip().lower()
    return any(keyword in lowered for keyword in PERSONAL_VIDEO_KEYWORDS)


def is_creator_made_video(text: str | None) -> bool:
    """True when a reel is not an obvious personal/vlog video."""
    return not is_personal_video(text)


def _reel_search_text(reel: SourceItem) -> str:
    """All human text from a reel, so caption/metadata personal markers are seen."""
    return " ".join(
        part for part in (reel.title, reel.description, reel.label) if part
    )


def _reel_keys(reel: SourceItem) -> set[str]:
    """Both seen-key forms for a reel URL, so profile and backup keys dedupe."""
    return {
        reel.key,
        queue_seen_key(reel.url),
        instagram_seen_key(reel.url),
    }


# Compatibility aliases for callers/tests using other names.
is_personal_reel = is_personal_video
is_creator_made_clip = is_creator_made_video
is_creator_made = is_creator_made_video
personal_video_keywords = PERSONAL_VIDEO_KEYWORDS



def instagram_candidates(
    seen_keys: Iterable[str],
    *,
    profiles: Iterable[str] | None = None,
    backup_links: Iterable[str] | None = None,
    env: Mapping[str, str] | None = None,
    max_candidates: int = 50,
    rng: random.Random | None = None,
    profile_limit: int = 50,
) -> list[SourceItem]:
    """Build unseen Instagram candidates: one random profile first, then backups."""
    rng = rng if rng is not None else random
    seen = {str(key) for key in (seen_keys or [])}
    used: set[str] = set(seen)
    candidates: list[SourceItem] = []
    profile_list = [str(item).strip() for item in (profiles or []) if str(item).strip()]
    rng.shuffle(profile_list)

    for profile in profile_list:
        try:
            reels = list_profile_reels(profile, env=env, limit=profile_limit)
        except Exception as exc:
            log.warning("Could not read profile %s: %s", profile, exc)
            reels = []

        fresh: list[SourceItem] = []
        for reel in reels:
            reel_keys = _reel_keys(reel)
            if not reel_keys.isdisjoint(used):
                continue
            if is_personal_video(_reel_search_text(reel)):
                continue
            fresh.append(reel)
        if not fresh:
            continue
        # Randomise so we do not always take the latest reel.
        rng.shuffle(fresh)

        for reel in fresh:
            reel_keys = _reel_keys(reel)
            if not reel_keys.isdisjoint(used):
                continue
            used.update(reel_keys)
            candidates.append(reel)
            if len(candidates) >= max_candidates:
                break
        # Use one randomly chosen profile per run; backups are the fallback.
        break

    # Backup links stay behind the profile reels: they are tried only when
    # every profile candidate fails to download or upload.
    backup_count = 0
    backup_limit = max(1, int(max_candidates))
    for link in backup_links or []:
        url = str(link).strip()
        if not url:
            continue
        key = queue_seen_key(url)
        if not {key, instagram_seen_key(url)}.isdisjoint(used):
            continue
        used.update({key, instagram_seen_key(url)})
        candidates.append(
            SourceItem(
                key=key,
                kind="backup",
                url=url,
                page_url=url,
                download_url=url,
                credit="Credit: Instagram backup link",
                query="instagram backup",
                source_id=url,
                label=url,
                duration_hint=0.0,
            )
        )
        backup_count += 1
        if backup_count >= backup_limit:
            break

    return candidates


# Compatibility aliases for tests or callers using other names.
profile_candidates = instagram_candidates
instagram_profile_candidates = instagram_candidates
fetch_profile_reels = list_profile_reels
list_instagram_reels = list_profile_reels
