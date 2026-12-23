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

import re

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


# Last probe results for diagnostics (cookie summary + per-endpoint status).
_last_probe_results: dict = {}
_last_cookie_summary: dict = {}


def get_last_probe_results() -> dict:
    return dict(_last_probe_results or {})


def get_last_cookie_summary() -> dict:
    return dict(_last_cookie_summary or {})


def _cookie_summary(entries):
    names = {e["name"] for e in (entries or [])}
    now = int(_time.time())
    expiries = [e["expires"] for e in (entries or []) if e.get("expires", 0) > 0]
    min_exp = min(expiries) if expiries else None
    expired_count = sum(
        1 for e in (entries or []) if e.get("expires", 0) > 0 and e["expires"] < now
    )
    return {
        "count": len(entries or []),
        "names_present": sorted(names),
        "has_sessionid": "sessionid" in names,
        "has_csrftoken": "csrftoken" in names,
        "has_ds_user_id": "ds_user_id" in names,
        "expired_count": expired_count,
        "min_expiry": min_exp,
    }


def _extract_user_and_edges(data):
    """Extract (username/pk, list of media dicts) from various Instagram JSON shapes."""
    if not isinstance(data, dict):
        return None, []
    user = None
    # web_profile_info shape
    if isinstance(data.get("data"), dict) and isinstance(data["data"].get("user"), dict):
        user = data["data"]["user"]
    # graphql shape
    if user is None and isinstance(data.get("graphql"), dict) and isinstance(data["graphql"].get("user"), dict):
        user = data["graphql"]["user"]
    # top-level user
    if user is None and isinstance(data.get("user"), dict):
        user = data["user"]
    if not isinstance(user, dict):
        return None, []
    pk = user.get("id") or user.get("pk") or user.get("pk_id")
    edges = []
    for key in ("edge_owner_to_timeline_media", "edge_felix_video_timeline"):
        container = user.get(key)
        if isinstance(container, dict):
            edges.extend(container.get("edges") or [])
    # clips connection
    clips = user.get("clips_connection")
    if isinstance(clips, dict):
        edges.extend(clips.get("edges") or [])
    # direct list of items
    for key in ("items", "media"):
        val = user.get(key)
        if isinstance(val, list):
            for v in val:
                if isinstance(v, dict):
                    edges.append({"node": v})
    medias = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        node = edge.get("node", edge)
        if isinstance(node, dict) and isinstance(node.get("media"), dict):
            medias.append(node["media"])
        elif isinstance(node, dict):
            medias.append(node)
    return (str(pk) if pk else None), medias


def probe_profile_endpoints(username, env, timeout=30):
    """Probe several Instagram endpoints; log status + body snippet; return results."""
    global _last_probe_results, _last_cookie_summary
    entries = _parse_cookie_entries(env)
    cookies = {e["name"]: e["value"] for e in entries}
    cookie_header = _cookie_header(cookies)
    summary = _cookie_summary(entries)
    _last_cookie_summary = summary
    log.info("[IG_PROBE] cookie summary: %s", summary)

    desktop_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
    )
    mobile_ua = MOBILE_UA
    probes = []
    probes.append(
        ("i_web_profile_info_mobile", f"https://i.instagram.com/api/v1/users/web_profile_info/?username={username}", {"User-Agent": mobile_ua, "X-IG-App-ID": "936619743392459"})
    )
    probes.append(
        ("www_web_profile_info_mobile", f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}", {"User-Agent": mobile_ua, "X-IG-App-ID": "936619743392459"})
    )
    probes.append(
        ("www_web_profile_info_desktop", f"https://www.instagram.com/api/v1/users/web_profile_info/?username={username}", {"User-Agent": desktop_ua, "X-IG-App-ID": "936619743392459", "Referer": f"https://www.instagram.com/{username}/"})
    )
    probes.append(
        ("profile_a1_dis", f"https://www.instagram.com/{username}/?__a=1&__d=dis", {"User-Agent": desktop_ua, "X-IG-App-ID": "936619743392459"})
    )
    probes.append(
        ("profile_page_desktop", f"https://www.instagram.com/{username}/", {"User-Agent": desktop_ua, "Referer": f"https://www.instagram.com/{username}/"})
    )

    results = []
    for name, url, extra in probes:
        headers = {"Cookie": cookie_header}
        headers.update(extra)
        try:
            resp = _http_get(url, headers=headers, timeout=timeout)
            body = (getattr(resp, "text", "") or "")[:200]
            pk, medias = None, []
            try:
                pk, medias = _extract_user_and_edges(resp.json())
            except Exception:
                pk, medias = None, []
            log.info("[IG_PROBE] %s -> HTTP %s pk=%s medias=%d body=%r", name, resp.status_code, pk, len(medias), body)
            results.append({"name": name, "url": url, "status": resp.status_code, "body": body, "pk": pk, "medias": medias})
        except Exception as exc:
            log.warning("[IG_PROBE] %s -> error %s", name, exc)
            results.append({"name": name, "url": url, "status": None, "error": str(exc), "body": ""})
    _last_probe_results = {"cookies": summary, "endpoints": results}
    return _last_probe_results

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


def _parse_cookie_entries(env):
    """Parse Netscape cookie lines into a list of dicts (name/value/expires/domain)."""
    import base64

    b64 = str((env or {}).get("YTDLP_COOKIES_B64", "") or "").strip()
    raw = str((env or {}).get("YTDLP_COOKIES", "") or "")
    data = None
    if b64:
        try:
            data = base64.b64decode(b64)
        except Exception:
            data = None
    elif raw.strip():
        data = raw.encode("utf-8")
    if not data:
        return []
    entries = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 7:
            try:
                expires = int(parts[4])
            except (TypeError, ValueError):
                expires = 0
            entries.append(
                {
                    "name": parts[5],
                    "value": parts[6],
                    "expires": expires,
                    "domain": parts[0],
                }
            )
    return entries


def _cookies_from_env(env):
    return {entry["name"]: entry["value"] for entry in _parse_cookie_entries(env)}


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


def _listing_relay(env):
    """Return the configured listing relay name (default: none)."""
    return str((env or {}).get("VTA_LISTING_RELAY", "none") or "none").strip().lower()


def _relay_fetch_cloudflare(username, env, cookies):
    """Fetch profile info via a Cloudflare Worker relay. Returns (pk, medias, error)."""
    base = str(
        (env or {}).get("VTA_RELAY_URL")
        or (env or {}).get("CLOUDFLARE_RELAY_URL")
        or ""
    ).strip()
    if not base:
        return None, None, "cloudflare relay skipped: VTA_RELAY_URL not set"
    cookie_header = _cookie_header(cookies)
    if not cookie_header:
        return None, None, "cloudflare relay skipped: no cookies"
    headers = {"Cookie": cookie_header}
    token = str((env or {}).get("VTA_RELAY_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        resp = _http_get(
            base.rstrip("/") + "/profile",
            params={"username": username},
            headers=headers,
            timeout=30,
        )
    except Exception as exc:
        return None, None, f"cloudflare relay error: {exc}"
    if getattr(resp, "status_code", 0) != 200:
        body = (getattr(resp, "text", "") or "")[:120]
        return None, None, f"cloudflare relay HTTP {resp.status_code}: {body}"
    try:
        pk, medias = _extract_user_and_edges(resp.json())
    except Exception as exc:
        return None, None, f"cloudflare relay parse error: {exc}"
    if not pk and not medias:
        return None, None, "cloudflare relay returned no profile"
    return pk, medias, ""


def _firecrawl_scrape(url, api_key, timeout=60):
    """Scrape one URL via Firecrawl. Returns (text, error)."""
    try:
        resp = requests.post(
            "https://api.firecrawl.dev/v1/scrape",
            headers={
                "Authorization": "Bearer " + api_key,
                "Content-Type": "application/json",
            },
            json={"url": url, "formats": ["html", "markdown"], "proxy": "stealth", "waitFor": 1000},
            timeout=timeout,
        )
    except Exception as exc:
        return None, f"firecrawl request error: {exc}"
    if resp.status_code != 200:
        return None, f"firecrawl HTTP {resp.status_code}: {(resp.text or '')[:120]}"
    try:
        data = resp.json()
    except Exception:
        return resp.text, ""
    content = ""
    if isinstance(data, dict):
        inner = data.get("data") if isinstance(data.get("data"), dict) else {}
        content = (
            (inner.get("markdown") if isinstance(inner, dict) else None)
            or (inner.get("html") if isinstance(inner, dict) else None)
            or (inner.get("rawHtml") if isinstance(inner, dict) else None)
            or ""
        )
    if not content:
        content = resp.text or ""
    return content, ""


def _parse_profile_from_text(text):
    """Try to extract (pk, medias) from a scraped page body."""
    if not text:
        return None, []
    candidates = []
    try:
        candidates.append(json.loads(text))
    except Exception:
        pass
    for match in re.finditer(
        r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', text, re.S | re.I
    ):
        try:
            candidates.append(json.loads(match.group(1)))
        except Exception:
            continue
    match = re.search(r'window\._sharedData\s*=\s*(\{.*?\})\s*;', text, re.S)
    if match:
        try:
            candidates.append(json.loads(match.group(1)))
        except Exception:
            pass
    for match in re.finditer(r'(\{.*\})', text, re.S):
        chunk = match.group(1)
        if len(chunk) < 80:
            continue
        try:
            candidates.append(json.loads(chunk))
        except Exception:
            continue
        break
    for obj in candidates:
        pk, medias = _extract_user_and_edges(obj)
        if pk or medias:
            return pk, medias
    return None, []


def _relay_fetch_firecrawl(username, env):
    """Fetch profile info via Firecrawl scrape. Returns (pk, medias, error)."""
    api_key = str((env or {}).get("FIRECRAWL_API_KEY") or "").strip()
    if not api_key:
        return None, None, "firecrawl relay skipped: FIRECRAWL_API_KEY not set"
    urls = [
        f"https://www.instagram.com/{username}/?__a=1&__d=dis",
        f"https://www.instagram.com/{username}/",
    ]
    last_error = ""
    for target_url in urls:
        content, err = _firecrawl_scrape(target_url, api_key, timeout=60)
        if err:
            last_error = err
            continue
        pk, medias = _parse_profile_from_text(content or "")
        if pk or medias:
            return pk, medias, ""
        last_error = f"firecrawl: no profile parsed from {target_url}"
    return None, None, last_error or "firecrawl: no profile"


def _relay_profile_data(username, env, cookies):
    """Dispatch to the configured relay. Returns (pk, medias, error)."""
    relay = _listing_relay(env)
    if relay == "cloudflare":
        return _relay_fetch_cloudflare(username, env, cookies)
    if relay == "firecrawl":
        return _relay_fetch_firecrawl(username, env)
    return None, None, ""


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
    entries = _parse_cookie_entries(source_env)
    cookies = {e["name"]: e["value"] for e in entries}
    if not cookies:
        reason = "Instagram cookies are missing; cannot list profile (no session)"
        log.warning("%s: %s", reason, profile_url)
        _set_last_profile_listing_error(reason)
        probe_profile_endpoints(username, source_env, timeout=min(timeout, 30))
        return []

    # Optional relay path (default off). Falls through to direct probe on failure.
    relay = _listing_relay(source_env)
    if relay in ("cloudflare", "firecrawl"):
        pk, medias, err = _relay_profile_data(username, source_env, cookies)
        if pk or medias:
            reels = []
            for media in (medias or []):
                item = _media_to_source_item(
                    media, username, f"https://www.instagram.com/{username}/"
                )
                if item is not None:
                    reels.append(item)
                    if len(reels) >= max(1, int(limit)):
                        break
            if reels:
                log.info(
                    "[IG_RELAY] using %s (pk=%s, reels=%d)", relay, pk, len(reels)
                )
                _set_last_profile_listing_error("")
                return reels[: max(1, int(limit))]
        if err:
            log.warning("%s", err)
            _set_last_profile_listing_error(err)

    try:
        probe = probe_profile_endpoints(username, source_env, timeout=min(timeout, 30))
        endpoints = probe.get("endpoints", [])
        # Pick the first endpoint that returned 200 and yields a pk + reels.
        chosen = None
        chosen_medias = []
        chosen_pk = None
        for ep in endpoints:
            if ep.get("status") != 200:
                continue
            pk = ep.get("pk")
            medias = ep.get("medias") or []
            if pk:
                chosen = ep
                chosen_pk = pk
                chosen_medias = medias
                break
        if not chosen:
            statuses = [str(e.get("status")) for e in endpoints]
            if all(s in ("404", "401", "403") for s in statuses) or not any(s == "200" for s in statuses):
                reason = (
                    f"cookies rejected by Instagram, refresh needed "
                    f"(statuses={statuses})"
                )
            else:
                status = _last_http_status
                reason = (
                    f"Instagram profile listing blocked for {username}: "
                    f"no endpoint returned a usable profile (statuses={statuses})"
                )
            log.warning(reason)
            _set_last_profile_listing_error(reason)
            return []
        # Build reels from chosen_medias.
        reels = []
        for media in chosen_medias:
            item = _media_to_source_item(media, username, f"https://www.instagram.com/{username}/")
            if item is not None:
                reels.append(item)
                if len(reels) >= max(1, int(limit)):
                    break
        if not reels:
            reason = (
                f"Instagram profile listing returned no reels for {username} "
                f"(endpoint={chosen['name']}, pk={chosen_pk})"
            )
            log.warning(reason)
            _set_last_profile_listing_error(reason)
            return []
        log.info(
            "[IG_PROBE] using endpoint %s (pk=%s, reels=%d)",
            chosen["name"],
            chosen_pk,
            len(reels),
        )
        _set_last_profile_listing_error("")
        return reels[: max(1, int(limit))]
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


# Compatibility aliases for tests or callers using other names.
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
    uploaded_links: Iterable[str] | None = None,
    uploaded_file: str | Path | None = None,
    uploaded_log_file: str | Path | None = None,
    uploaded_record_file: str | Path | None = None,
) -> list[SourceItem]:
    """Build unseen Instagram candidates: one random profile first, then backups."""
    rng = rng if rng is not None else random
    seen = {str(key) for key in (seen_keys or [])}
    used: set[str] = set(seen)
    # Permanent record: never re-add a link already uploaded.
    uploaded_path = uploaded_file or uploaded_log_file or uploaded_record_file
    uploaded_link_set: set[str] = set(uploaded_links or [])
    uploaded_caption_set: set[str] = set()
    try:
        from .pipeline import load_uploaded_links, load_uploaded_captions

        if uploaded_path:
            uploaded_link_set |= load_uploaded_links(uploaded_path)
            uploaded_caption_set |= load_uploaded_captions(uploaded_path)
        else:
            # Fall back to the default record location.
            uploaded_link_set |= load_uploaded_links(None)
            uploaded_caption_set |= load_uploaded_captions(None)
    except Exception:
        pass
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
            if reel.url in uploaded_link_set:
                continue
            caption = " ".join((reel.title or reel.description or "").split()).lower()
            if caption and caption in uploaded_caption_set:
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
        if url in uploaded_link_set:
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


# Compatibility aliases for tests or callers using other names.
profile_candidates = instagram_candidates
instagram_profile_candidates = instagram_candidates
fetch_profile_reels = list_profile_reels
list_instagram_reels = list_profile_reels
