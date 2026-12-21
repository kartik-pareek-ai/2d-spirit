"""Auto mode: pick unseen portrait stock videos from Pexels and Pixabay."""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, Mapping

import requests

from .acquire import SourceItem, sanitize_text

log = logging.getLogger("vta.stock")

PEXELS_SEARCH_URL = "https://api.pexels.com/v1/videos/search"
PIXABAY_VIDEOS_URL = "https://pixabay.com/api/videos/"
USER_AGENT = "video-to-anime/1.0 (+https://github.com/kartik-pareek-ai/video-to-anime)"

# A rotating pool keeps daily stock picks varied.
QUERIES: tuple[str, ...] = (
    "anime city night",
    "nature waterfall",
    "rainy street",
    "cherry blossom",
    "mountain sunrise",
    "ocean waves",
    "forest sunlight",
    "neon city",
    "vintage train",
    "sky clouds timelapse",
    "autumn leaves",
    "street food market",
)

MIN_STOCK_DURATION = 5.0
MAX_STOCK_DURATION = 600.0


class StockError(RuntimeError):
    """Raised when no usable stock candidate can be found."""


def _file_rank(width: int, height: int) -> tuple[int, int, int, int, int]:
    """Prefer portrait, HD-but-not-4K files, then larger portrait-friendly sizes."""
    w, h = max(0, int(width or 0)), max(0, int(height or 0))
    if w == 0 or h == 0:
        return (0, 0, 0, 0, -10_000)
    short, long = min(w, h), max(w, h)
    portrait = int(h > w)
    in_hd_band = int(720 <= short and long <= 1920)
    not_huge = int(long <= 1920)
    return (portrait, in_hd_band, not_huge, short, -abs(long - 1920))


def _candidate_rank(item: SourceItem) -> tuple[int, int, int, float]:
    return (
        int(item.portrait),
        int(min(item.width, item.height) >= 720) if item.width and item.height else 0,
        int(max(item.width, item.height) <= 1920) if item.width and item.height else 0,
        -abs(item.duration_hint - 35.0),
    )


def _duration(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return result if result > 0 else 0.0


def parse_pexels(payload: Mapping[str, Any] | Any, query: str) -> list[SourceItem]:
    """Convert a Pexels ``/v1/videos/search`` response into candidates."""
    if not isinstance(payload, Mapping):
        return []
    videos = payload.get("videos")
    if not isinstance(videos, list):
        return []
    results: list[SourceItem] = []
    for video in videos:
        if not isinstance(video, Mapping):
            continue
        duration = _duration(video.get("duration"))
        if duration < MIN_STOCK_DURATION or duration > MAX_STOCK_DURATION:
            continue
        files = video.get("video_files")
        if not isinstance(files, list):
            continue
        best: tuple[tuple[int, int, int, int, int], Mapping[str, Any]] | None = None
        for video_file in files:
            if not isinstance(video_file, Mapping):
                continue
            link = str(video_file.get("link") or "").strip()
            file_type = str(video_file.get("file_type") or "").lower()
            if not link or "mp4" not in file_type:
                continue
            width = int(video_file.get("width") or 0)
            height = int(video_file.get("height") or 0)
            ranked = _file_rank(width, height)
            if best is None or ranked > best[0]:
                best = (ranked, video_file)
        if best is None:
            continue
        chosen = best[1]
        width = int(chosen.get("width") or 0)
        height = int(chosen.get("height") or 0)
        video_id = str(video.get("id") or "").strip()
        if not video_id:
            continue
        user = video.get("user") if isinstance(video.get("user"), Mapping) else {}
        author = str(user.get("name") or "unknown").strip()
        page_url = str(video.get("url") or "").strip()
        results.append(
            SourceItem(
                key=f"pexels:{video_id}",
                kind="stock",
                url=page_url or str(chosen.get("link")),
                page_url=page_url,
                download_url=str(chosen.get("link")),
                credit=f"Video by {author} on Pexels",
                query=query,
                source_id=video_id,
                label=query,
                duration_hint=duration,
                width=width,
                height=height,
                portrait=height > width,
                headers={"User-Agent": USER_AGENT},
            )
        )
    return results


def parse_pixabay(payload: Mapping[str, Any] | Any, query: str) -> list[SourceItem]:
    """Convert a Pixabay ``/api/videos/`` response into candidates."""
    if not isinstance(payload, Mapping):
        return []
    hits = payload.get("hits")
    if not isinstance(hits, list):
        return []
    results: list[SourceItem] = []
    for hit in hits:
        if not isinstance(hit, Mapping):
            continue
        duration = _duration(hit.get("duration"))
        if duration < MIN_STOCK_DURATION or duration > MAX_STOCK_DURATION:
            continue
        renditions = hit.get("videos")
        if not isinstance(renditions, Mapping):
            continue
        best: tuple[tuple[int, int, int, int, int], Mapping[str, Any]] | None = None
        for name in ("large", "medium", "small", "tiny"):
            rendition = renditions.get(name)
            if not isinstance(rendition, Mapping):
                continue
            link = str(rendition.get("url") or "").strip()
            if not link:
                continue
            width = int(rendition.get("width") or 0)
            height = int(rendition.get("height") or 0)
            ranked = _file_rank(width, height)
            if best is None or ranked > best[0]:
                best = (ranked, rendition)
        if best is None:
            continue
        chosen = best[1]
        width = int(chosen.get("width") or 0)
        height = int(chosen.get("height") or 0)
        video_id = str(hit.get("id") or "").strip()
        if not video_id:
            continue
        author = str(hit.get("user") or "unknown").strip()
        page_url = str(hit.get("pageURL") or "").strip()
        if not page_url:
            page_url = f"https://pixabay.com/videos/id-{video_id}/"
        results.append(
            SourceItem(
                key=f"pixabay:{video_id}",
                kind="stock",
                url=page_url or str(chosen.get("url")),
                page_url=page_url,
                download_url=str(chosen.get("url")),
                credit=f"Video by {author} on Pixabay",
                query=query,
                source_id=video_id,
                label=query,
                duration_hint=duration,
                width=width,
                height=height,
                portrait=height > width,
                headers={"User-Agent": USER_AGENT},
            )
        )
    return results


def fetch_pexels(
    api_key: str,
    query: str,
    *,
    per_page: int = 15,
    page: int = 1,
    http_get: Callable[..., Any] = requests.get,
    timeout: int = 25,
) -> list[SourceItem]:
    try:
        response = http_get(
            PEXELS_SEARCH_URL,
            headers={"Authorization": api_key, "User-Agent": USER_AGENT},
            params={
                "query": query,
                "orientation": "portrait",
                "size": "medium",
                "per_page": per_page,
                "page": page,
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise StockError(f"Pexels request failed: {sanitize_text(exc)}") from None
    if getattr(response, "status_code", 500) != 200:
        body = sanitize_text(getattr(response, "text", ""))[:180]
        raise StockError(f"Pexels HTTP {getattr(response, 'status_code', '?')}: {body}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise StockError(f"Pexels returned invalid JSON: {exc}") from exc
    return parse_pexels(payload, query)


def fetch_pixabay(
    api_key: str,
    query: str,
    *,
    per_page: int = 20,
    page: int = 1,
    http_get: Callable[..., Any] = requests.get,
    timeout: int = 25,
) -> list[SourceItem]:
    try:
        response = http_get(
            PIXABAY_VIDEOS_URL,
            params={
                "key": api_key,
                "q": query,
                "video_type": "film",
                "per_page": per_page,
                "page": page,
                "safesearch": "true",
                "order": "popular",
            },
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise StockError(f"Pixabay request failed: {sanitize_text(exc)}") from None
    if getattr(response, "status_code", 500) != 200:
        body = sanitize_text(getattr(response, "text", ""))[:180]
        raise StockError(f"Pixabay HTTP {getattr(response, 'status_code', '?')}: {body}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise StockError(f"Pixabay returned invalid JSON: {exc}") from exc
    return parse_pixabay(payload, query)


def filter_candidates(candidates: Iterable[SourceItem], seen_keys: Iterable[str]) -> list[SourceItem]:
    """Drop seen keys and duplicates, keeping first occurrence order."""
    seen = set(seen_keys)
    output: list[SourceItem] = []
    used_here: set[str] = set()
    for candidate in candidates:
        if candidate.key in seen or candidate.key in used_here:
            continue
        used_here.add(candidate.key)
        output.append(candidate)
    return output


def rank_candidates(candidates: Iterable[SourceItem]) -> list[SourceItem]:
    """Stable sort: portrait, HD, not huge, duration close to 35 s."""
    return sorted(candidates, key=_candidate_rank, reverse=True)


def stock_candidates(
    seen_keys: Iterable[str],
    *,
    day: date | datetime | None = None,
    max_candidates: int = 12,
    pexels_key: str | None = None,
    pixabay_key: str | None = None,
    env: Mapping[str, str] | None = None,
    http_get: Callable[..., Any] = requests.get,
    max_queries: int = 4,
) -> list[SourceItem]:
    """Fetch unseen stock candidates.

    Queries rotate by day. Missing keys or provider errors are tolerated as long
    as the other provider still returns usable candidates.
    """
    source_env = os.environ if env is None else env
    pexels_key = (
        pexels_key if pexels_key is not None else str(source_env.get("PEXELS_API_KEY", "")).strip()
    )
    pixabay_key = (
        pixabay_key if pixabay_key is not None else str(source_env.get("PIXABAY_API_KEY", "")).strip()
    )
    if not pexels_key and not pixabay_key:
        raise StockError(
            "Auto mode needs PEXELS_API_KEY and/or PIXABAY_API_KEY when the queue is empty."
        )
    if isinstance(day, datetime):
        day = day.date()
    if day is None:
        day = datetime.now(timezone.utc).date()

    seen = set(seen_keys)
    start = day.toordinal() % len(QUERIES)
    collected: list[SourceItem] = []
    errors: list[str] = []
    ok_calls = 0

    for offset in range(min(max_queries, len(QUERIES))):
        query = QUERIES[(start + offset) % len(QUERIES)]
        if pexels_key:
            try:
                found = fetch_pexels(pexels_key, query, http_get=http_get)
                collected.extend(found)
                ok_calls += 1
            except Exception as exc:  # provider failure should not kill the run
                error_text = sanitize_text(exc)
                errors.append(f"Pexels[{query}]: {error_text}")
                log.warning("Pexels search failed for %r: %s", query, error_text)
        if pixabay_key:
            try:
                found = fetch_pixabay(pixabay_key, query, http_get=http_get)
                collected.extend(found)
                ok_calls += 1
            except Exception as exc:
                error_text = sanitize_text(exc)
                errors.append(f"Pixabay[{query}]: {error_text}")
                log.warning("Pixabay search failed for %r: %s", query, error_text)
        if len(filter_candidates(collected, seen)) >= 8:
            break

    fresh = rank_candidates(filter_candidates(collected, seen))
    if not fresh:
        detail = "; ".join(errors[-4:]) if errors else "providers returned no unseen clips"
        raise StockError(f"No unseen stock videos found ({detail})")
    if ok_calls == 0:
        log.warning("All stock API calls failed, but errors were tolerated: %s", errors[-2:])
    return fresh[: max(1, max_candidates)]
