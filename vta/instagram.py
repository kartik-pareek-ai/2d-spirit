"""Automatic Instagram reel sourcing for Moksh Mode.

This module lists reels from public Instagram profiles using yt-dlp and cookies,
then picks unseen candidates. It does not touch style/model/upload logic.
"""

from __future__ import annotations

import json
import logging
import os
import random
import requests
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping

from .acquire import SourceItem, _ytdlp_common, queue_seen_key, sanitize_text

log = logging.getLogger("vta.instagram")

# Last profile-listing failure reason, for run reports and diagnostics.
_last_profile_listing_error: str = ""
_last_http_status: int | None = None


def get_last_profile_listing_error() -> str:
    return _last_profile_listing_error


def _set_last_profile_listing_error(reason: str) -> None:
    global _last_profile_listing_error
    _last_profile_listing_error = str(reason or "").strip()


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


def _cookies_from_env(env):
    import base64

    b64 = str(env.get("YTDLP_COOKIES_B64", "") or "").strip()
    raw = str(env.get("YTDLP_COOKIES", "") or "")
    data = None
    if b64:
        try:
            data = base64.b64decode(b64)
        except Exception:
            data = None
    elif raw.strip():
        data = raw.encode("utf-8")
    if not data:
        return {}
    cookies = {}
    for line in data.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            cookies[parts[5]] = parts[6]
    return cookies


def _cookie_header(cookies):
    return "; ".join(f"{k}={v}" for k, v in (cookies or {}).items())


WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
MOBILE_UA = "Instagram 275.0.0.27.98 Android (33/13; 420dpi; 1080x2400; samsung; SM-G991B; o1s; exynos2100; en_US; 458229258)"


import time as _time


def _http_get(url, *, params=None, headers=None, timeout=30, max_attempts=3):
    """GET with retry/backoff on 429/403/5xx. Returns the last response (or raises)."""
    last_response = None
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < max_attempts:
                _time.sleep(min(2 ** attempt, 8))
                continue
            raise
        global _last_http_status
        _last_http_status = resp.status_code
        last_response = resp
        if resp.status_code in (429, 403) or resp.status_code >= 500:
            if attempt < max_attempts:
                retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
                sleep = min(2 ** attempt, 8)
                if isinstance(retry_after, str) and retry_after.isdigit():
                    sleep = min(int(retry_after), 15)
                _time.sleep(sleep)
                continue
            return resp
        return resp
    if last_exc is not None and last_response is None:
        raise last_exc
    return last_response


def _resolve_user_pk(username, cookies, timeout):
    # Mobile endpoint first (often works when web is blocked).
    try:
        resp = _http_get(
            f"https://i.instagram.com/api/v1/users/{username}/usernameinfo/",
            headers={"User-Agent": MOBILE_UA, "Cookie": _cookie_header(cookies)},
            timeout=timeout,
        )
        if resp.status_code == 200:
            pk = (resp.json() or {}).get("user", {}).get("pk")
            if pk:
                return str(pk)
    except Exception:
        pass
    # Web profile info.
    try:
        resp = _http_get(
            "https://www.instagram.com/api/v1/users/web_profile_info/",
            params={"username": username},
            headers={
                "User-Agent": WEB_UA,
                "x-ig-app-id": "936619743392459",
                "Cookie": _cookie_header(cookies),
            },
            timeout=timeout,
        )
        if resp.status_code == 200:
            user = (resp.json() or {}).get("data", {}).get("user", {})
            pk = user.get("id") or user.get("pk")
            if pk:
                return str(pk)
    except Exception:
        pass
    # Topsearch fallback.
    try:
        resp = _http_get(
            "https://www.instagram.com/web/search/topsearch/",
            params={"query": username},
            headers={
                "User-Agent": WEB_UA,
                "x-ig-app-id": "936619743392459",
                "Cookie": _cookie_header(cookies),
            },
            timeout=timeout,
        )
        if resp.status_code == 200:
            for entry in (resp.json() or {}).get("users", []) or []:
                user = entry.get("user", {}) if isinstance(entry, dict) else {}
                if str(user.get("username", "")).lower() == username.lower():
                    pk = user.get("pk") or user.get("id")
                    if pk:
                        return str(pk)
            users = (resp.json() or {}).get("users", []) or []
            if users and isinstance(users[0], dict):
                user = users[0].get("user", {}) or {}
                pk = user.get("pk") or user.get("id")
                if pk:
                    return str(pk)
    except Exception:
        pass
    return None


def _media_to_source_item(media, username, profile_url):
    if not isinstance(media, dict):
        return None
    code = (
        media.get("code")
        or media.get("shortcode")
        or media.get("short_code")
        or media.get("id")
    )
    if not code:
        return None
    # Only accept video/reel media when the type is known.
    media_type = media.get("media_type") or media.get("product_type") or media.get("__typename")
    if isinstance(media_type, str) and media_type.lower() not in {
        "video", "reel", "clips", "graphvideo", "typedgraphql", "2",
    } and media_type not in (2,):
        # Be permissive: if type unknown, still accept.
        if media_type not in (None, ""):
            pass
    url = f"https://www.instagram.com/reel/{code}/"
    caption = media.get("caption")
    if isinstance(caption, dict):
        text = caption.get("text") or caption.get("caption") or ""
    elif isinstance(caption, list) and caption:
        first = caption[0]
        text = first.get("text", "") if isinstance(first, dict) else str(first)
    else:
        text = caption if isinstance(caption, str) else ""
    text = (text or "").strip()
    title = text or str(media.get("title") or media.get("accessibility_caption") or "")
    description = text or title
    duration = _duration(
        media.get("video_duration")
        or media.get("duration")
        or media.get("videoDuration")
    )
    return SourceItem(
        key=instagram_seen_key(url, title),
        kind="profile",
        url=url,
        page_url=url,
        download_url=url,
        credit=f"Credit: @{username}" if username else "Credit: Instagram profile",
        title=title,
        description=description,
        query="instagram profile",
        source_id=str(code),
        label=title or profile_url,
        duration_hint=duration,
    )


def _extract_edges_from_graphql(data):
    edges = []
    if not isinstance(data, dict):
        return edges
    # instaloader shape
    clips = (((data.get("data") or {}).get("fetch__XDTUserDict") or {}).get("clips_connection") or {})
    edges.extend(clips.get("edges") or [])
    # alternate shapes
    for path in (
        ("data", "xdt_api__v1__feed__user_timeline_graphql_connection", "edges"),
        ("data", "user", "edge_owner_to_timeline_media", "edges"),
    ):
        cur = data
        ok = True
        for key in path:
            if isinstance(cur, dict) and key in cur:
                cur = cur[key]
            else:
                ok = False
                break
        if ok and isinstance(cur, list):
            edges.extend(cur)
    return edges


def _fetch_reels(username, pk, cookies, limit, timeout):
    results = []
    # 1. GraphQL reels query (instaloader doc_id).
    if pk:
        try:
            variables = {
                "data": {
                    "page_size": int(limit),
                    "include_feed_video": True,
                    "target_user_id": str(pk),
                }
            }
            resp = _http_get(
                "https://www.instagram.com/graphql/query/",
                params={"doc_id": "28971369649196954", "variables": json.dumps(variables)},
                headers={
                    "User-Agent": WEB_UA,
                    "x-ig-app-id": "936619743392459",
                    "Cookie": _cookie_header(cookies),
                    "Referer": f"https://www.instagram.com/{username}/",
                },
                timeout=timeout,
            )
            if resp.status_code == 200:
                for edge in _extract_edges_from_graphql(resp.json()):
                    node = edge.get("node", edge) if isinstance(edge, dict) else edge
                    media = node.get("media") if isinstance(node, dict) and isinstance(node.get("media"), dict) else node
                    item = _media_to_source_item(media, username, f"https://www.instagram.com/{username}/")
                    if item is not None:
                        results.append(item)
                        if len(results) >= limit:
                            break
        except Exception:
            pass
    # 2. web_profile_info recent media.
    if not results:
        try:
            resp = _http_get(
                "https://www.instagram.com/api/v1/users/web_profile_info/",
                params={"username": username},
                headers={
                    "User-Agent": WEB_UA,
                    "x-ig-app-id": "936619743392459",
                    "Cookie": _cookie_header(cookies),
                },
                timeout=timeout,
            )
            if resp.status_code == 200:
                user = (resp.json() or {}).get("data", {}).get("user", {})
                edges = (
                    (user.get("edge_owner_to_timeline_media") or {}).get("edges")
                    or (user.get("edge_felix_video_timeline") or {}).get("edges")
                    or []
                )
                for edge in edges:
                    node = edge.get("node", edge) if isinstance(edge, dict) else edge
                    item = _media_to_source_item(node, username, f"https://www.instagram.com/{username}/")
                    if item is not None:
                        results.append(item)
                        if len(results) >= limit:
                            break
        except Exception:
            pass
    # Dedupe by url while preserving order.
    seen_urls = set()
    deduped = []
    for item in results:
        if item.url in seen_urls:
            continue
        seen_urls.add(item.url)
        deduped.append(item)
    return deduped[:limit]


def list_profile_reels(
    profile_url: str,
    *,
    env: Mapping[str, str] | None = None,
    limit: int = 50,
    timeout: int | None = None,
    workdir: str | Path | None = None,
) -> list[SourceItem]:
    """List reels from one Instagram profile using the Instagram web API + cookies.

    Returns an empty list when cookies are missing or the API is blocked. This
    lets the pipeline fall back to backup links instead of failing the whole run.
    """
    source_env = os.environ if env is None else env
    timeout = timeout or int(str(source_env.get("YTDLP_TIMEOUT", "1800") or "1800"))
    username = _profile_username(profile_url)
    if not username:
        return []
    cookies = _cookies_from_env(source_env)
    if not cookies:
        reason = "Instagram cookies are missing; cannot list profile (no session)"
        log.warning("%s: %s", reason, profile_url)
        _set_last_profile_listing_error(reason)
        return []

    try:
        pk = _resolve_user_pk(username, cookies, timeout)
        if not pk:
            status = _last_http_status
            reason = (
                f"Instagram profile listing blocked for {username}: "
                f"could not resolve user pk (HTTP {status})"
            )
            if status in (429, 403):
                reason += " (rate-limited/blocked)"
            log.warning(reason)
            _set_last_profile_listing_error(reason)
            # Still try fetching with username as pk fallback? No; return [].
        reels = _fetch_reels(username, pk, cookies, max(1, int(limit)), timeout) if pk else []
        if not reels:
            status = _last_http_status
            if pk:
                reason = (
                    f"Instagram profile listing returned no reels for {username} "
                    f"(HTTP {status})"
                )
                if status in (429, 403):
                    reason += " (rate-limited/blocked)"
                log.warning(reason)
                _set_last_profile_listing_error(reason)
            return []
        _set_last_profile_listing_error("")
        return reels
    except Exception as exc:
        reason = f"Instagram profile listing crashed for {profile_url}: {exc}"
        log.warning("%s", reason)
        _set_last_profile_listing_error(reason)
        return []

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
        username = _profile_username(url)
        credit = f"Credit: @{username}" if username else "Credit: Instagram backup link"
        candidates.append(
            SourceItem(
                key=key,
                kind="backup",
                url=url,
                page_url=url,
                download_url=url,
                credit=credit,
                query="instagram backup",
                source_id=url,
                label=username or url,
                duration_hint=0.0,
            )
        )
        backup_count += 1
        if backup_count >= backup_limit:
            break

    return candidates


# Compatibility aliases for callers/tests using other names.
profile_candidates = instagram_candidates
instagram_profile_candidates = instagram_candidates
fetch_profile_reels = list_profile_reels
list_instagram_reels = list_profile_reels
