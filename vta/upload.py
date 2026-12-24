"""Upload to YouTube Shorts and Instagram Reels, with a clean dry-run mode.

Secrets are read only from environment variables that GitHub Actions injects
from repository secrets. Values are never logged, returned or written to disk.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import requests

from .acquire import SourceItem
from .config import Settings
from .release_store import GitHubReleaseStore, ReleaseAsset

log = logging.getLogger("vta.upload")

YOUTUBE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
YOUTUBE_SHORTS_URL = "https://youtube.com/shorts/{video_id}"

DEFAULT_GRAPH_VERSION = "v27.0"
DEFAULT_GRAPH_BASE_URL = "https://graph.facebook.com"

YOUTUBE_SECRET_NAMES: tuple[str, ...] = (
    "YOUTUBE_CLIENT_ID",
    "YOUTUBE_CLIENT_SECRET",
    "YOUTUBE_REFRESH_TOKEN",
)
INSTAGRAM_SECRET_NAMES: tuple[str, ...] = (
    "INSTAGRAM_BUSINESS_ACCOUNT_ID",
    "INSTAGRAM_ACCESS_TOKEN",
)

YOUTUBE_CATEGORY_ID = "24"  # Entertainment
YOUTUBE_TAGS = ["anime", "anime art", "anime style", "shorts", "reels", "AnimeGANv3"]


class UploadError(RuntimeError):
    """Raised when a real upload fails. Dry-run never raises."""


@dataclass(frozen=True)
class UploadMetadata:
    title: str
    description: str
    caption: str
    tags: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "description": self.description,
            "caption": self.caption,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class UploadResult:
    platform: str
    status: str  # uploaded | dry_run | failed
    video_id: str | None = None
    url: str | None = None
    detail: str = ""
    dry_run: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "status": self.status,
            "video_id": self.video_id,
            "url": self.url,
            "detail": self.detail,
            "dry_run": self.dry_run,
        }


@dataclass
class UploadOutcome:
    results: list[UploadResult]
    errors: list[str]

    @property
    def any_uploaded(self) -> bool:
        return any(r.status == "uploaded" for r in self.results)

    @property
    def all_dry_run(self) -> bool:
        return not self.any_uploaded

    def as_list(self) -> list[dict[str, Any]]:
        return [result.as_dict() for result in self.results]


def _get_env(env: Mapping[str, str] | None, name: str, default: str = "") -> str:
    source = os.environ if env is None else env
    return str(source.get(name, default) or "").strip()


def missing_credentials(platform: str, env: Mapping[str, str] | None = None) -> list[str]:
    names = YOUTUBE_SECRET_NAMES if platform == "youtube" else INSTAGRAM_SECRET_NAMES
    return [name for name in names if not _get_env(env, name)]


def has_youtube_credentials(env: Mapping[str, str] | None = None) -> bool:
    return not missing_credentials("youtube", env)


def has_instagram_credentials(env: Mapping[str, str] | None = None) -> bool:
    return not missing_credentials("instagram", env)


def has_any_upload_credentials(env: Mapping[str, str] | None = None) -> bool:
    """True when at least one platform can do a real upload."""
    return has_youtube_credentials(env) or has_instagram_credentials(env)


_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE0F\U0000200D\U000020E3"
    "\U00002B00-\U00002BFF"
    "\U00002190-\U000021FF"
    "\U00002300-\U000023FF"
    "]"
)
_HASHTAG_RE = re.compile(r"#[\w\u0900-\u097F]+", re.UNICODE)
_IG_RESERVED_SEGMENTS = {
    "accounts",
    "direct",
    "explore",
    "p",
    "reel",
    "reels",
    "stories",
    "tv",
}


def _is_placeholder_credit(text: str) -> bool:
    """True for yt-dlp's fallback title like 'Video by username'."""
    return bool(re.match(r"^video by\s+@?[\w.\-]+$", str(text or "").strip(), re.IGNORECASE))


def strip_emojis(text: str) -> str:
    """Remove emoji characters and collapse whitespace, keeping Devanagari."""
    cleaned = _EMOJI_RE.sub("", str(text or ""))
    return " ".join(cleaned.split())


def instagram_username_from_url(url: str) -> str:
    """Extract the username from an Instagram reel/post/profile URL.

    Supports instagram.com/<username>/reel/<code>/, /reels/<code>/, /p/<code>/
    and plain profile URLs. Usernames may contain dots and underscores.
    """
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if host != "instagram.com" and not host.endswith(".instagram.com"):
        return ""
    segments = [segment for segment in parts.path.split("/") if segment]
    if not segments:
        return ""
    username = segments[0]
    if username.lower() in _IG_RESERVED_SEGMENTS:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9._]+", username):
        return ""
    if len(segments) >= 3:
        media_type = segments[1].lower()
        if media_type not in {"reel", "reels", "p", "tv"}:
            return ""
        return username
    if len(segments) == 1:
        return username
    return ""


def _credit_text(credit: str) -> str:
    """Normalise a source credit into the 'Credit: ...' wording."""
    text = str(credit or "").strip()
    prefix = "credit:"
    if text.lower().startswith(prefix):
        text = text[len(prefix):].strip()
        return f"Credit: {text}" if text else ""
    match = re.match(r"^video by\s+(.+)$", text, re.IGNORECASE)
    if match:
        who = match.group(1).strip()
        if re.fullmatch(r"@?[\w.\-]+", who):
            return f"Credit: @{who.lstrip('@')}"
    return text


def _caption_text(source: SourceItem) -> str:
    """Return the source caption for metadata, skipping yt-dlp placeholders."""
    for attr in ("description", "title"):
        text = str(getattr(source, attr, "") or "").strip()
        if text and not _is_placeholder_credit(text):
            return text
    return ""


def caption_hook(source: SourceItem) -> str:
    """First caption line with emoji removed; used as title and intro card text."""
    for attr in ("description", "title"):
        text = str(getattr(source, attr, "") or "").strip()
        if not text or _is_placeholder_credit(text):
            continue
        for raw_line in text.splitlines():
            line = strip_emojis(raw_line)
            if line:
                return line
    return ""


def source_hook(source: SourceItem) -> str:
    """Public alias for the hook line used by the edit step."""
    return caption_hook(source)


def _source_hashtags(source: SourceItem) -> list[str]:
    """Hashtags from the source caption, excluding YouTube/IG cross tags."""
    text = _caption_text(source)
    tags: list[str] = []
    seen: set[str] = set()
    for tag in _HASHTAG_RE.findall(text):
        lowered = tag.lower()
        if lowered in {"#shorts", "#reels"} or lowered in seen:
            continue
        seen.add(lowered)
        tags.append(tag)
    return tags


def _credit_for_source(source: SourceItem) -> str:
    credit_text = _credit_text(source.credit) if source.credit else ""
    if credit_text:
        return credit_text
    for candidate in (source.page_url, source.url):
        username = instagram_username_from_url(candidate)
        if username:
            return f"Credit: @{username}"
    return ""


def build_metadata(
    source: SourceItem, style_display: Any = "", duration: float | None = None
) -> UploadMetadata:
    """Build title/description/caption without relying on any LLM."""
    # Backward-compatible call shapes:
    #   build_metadata(source, duration)
    #   build_metadata(source, style_display, duration)
    if isinstance(style_display, (int, float)) and duration is None:
        duration = float(style_display)
        style_display = ""
    if duration is None:
        duration = 0.0
    hook = caption_hook(source)
    if source.kind == "stock" and source.query:
        query_title = source.query.strip().title()
        if query_title.lower().startswith("anime "):
            title = f"{query_title} #Shorts"
        else:
            title = f"Anime {query_title} #Shorts"
    else:
        title = hook
        if not title:
            fallback_title = strip_emojis(getattr(source, "title", ""))
            if not _is_placeholder_credit(fallback_title):
                title = fallback_title
        # Queue reposts must never get the generic placeholder title.
        title = title or "Anime Short"
    title = title[:100]

    credit_text = _credit_for_source(source)
    source_lines: list[str] = []
    if source.page_url and source.kind == "stock":
        source_lines.append(source.page_url)

    original_text = _caption_text(source)
    if original_text and original_text == title:
        # avoid duplicating the title when no separate caption exists
        original_text = ""

    # Credit for queue sources goes into the YouTube description too (no links).
    desc_parts: list[str] = []
    if original_text:
        desc_parts.append(original_text)
    if source.kind == "queue" and credit_text:
        desc_parts.append(credit_text)
    desc_parts.extend(source_lines)
    desc_parts.append("#shorts #reels")
    description = "\n\n".join(desc_parts)[:5000]

    # Instagram caption: hook line, source hashtags, blank line, credit last.
    caption_lines: list[str] = [hook or title]
    hashtags = _source_hashtags(source)
    if hashtags:
        caption_lines.append(" ".join(hashtags))
    caption_parts = ["\n".join(caption_lines)]
    if credit_text:
        caption_parts.append(credit_text)
    caption = "\n\n".join(caption_parts)[:2200]
    return UploadMetadata(title=title, description=description, caption=caption, tags=list(YOUTUBE_TAGS))


def upload_youtube(
    video_path: str | Path,
    metadata: UploadMetadata,
    settings: Settings,
    env: Mapping[str, str] | None = None,
) -> UploadResult:
    """Upload a Short via YouTube Data API resumable upload, or log a dry run."""
    video_path = Path(video_path)
    size = video_path.stat().st_size
    privacy = _get_env(env, "YOUTUBE_PRIVACY_STATUS", "public").lower()
    if privacy not in {"public", "unlisted", "private"}:
        privacy = "public"
    missing = missing_credentials("youtube", env)
    if settings.dry_run or missing:
        reason = "DRY_RUN=1" if settings.dry_run else "missing secrets: " + ", ".join(missing)
        log.info(
            "[DRY_RUN] YouTube: no upload (%s). Would upload %s (%d bytes): title=%r privacy=%s",
            reason,
            video_path.name,
            size,
            metadata.title,
            privacy,
        )
        return UploadResult(
            platform="youtube", status="dry_run", detail=reason, dry_run=True
        )

    client_id = _get_env(env, "YOUTUBE_CLIENT_ID")
    client_secret = _get_env(env, "YOUTUBE_CLIENT_SECRET")
    refresh_token = _get_env(env, "YOUTUBE_REFRESH_TOKEN")

    try:
        token_response = requests.post(
            YOUTUBE_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            timeout=40,
        )
    except requests.RequestException as exc:
        raise UploadError(f"YouTube OAuth request failed: {str(exc)[:200]}") from exc
    if token_response.status_code != 200:
        raise UploadError(
            f"YouTube OAuth token refresh failed (HTTP {token_response.status_code}): "
            f"{token_response.text[:300]}"
        )
    try:
        access_token = str(token_response.json()["access_token"])
    except Exception as exc:
        raise UploadError(f"YouTube OAuth response had no access_token: {exc}") from exc
    auth_headers = {"Authorization": f"Bearer {access_token}"}

    try:
        session_response = requests.post(
            YOUTUBE_UPLOAD_URL,
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={
                **auth_headers,
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(size),
                "X-Upload-Content-Type": "video/mp4",
            },
            json={
                "snippet": {
                    "title": metadata.title,
                    "description": metadata.description,
                    "tags": metadata.tags,
                    "categoryId": YOUTUBE_CATEGORY_ID,
                },
                "status": {
                    "privacyStatus": privacy,
                    "selfDeclaredMadeForKids": False,
                },
            },
            timeout=60,
        )
    except requests.RequestException as exc:
        raise UploadError(f"YouTube resumable session request failed: {str(exc)[:200]}") from exc
    if session_response.status_code not in (200, 201):
        raise UploadError(
            f"YouTube resumable session failed (HTTP {session_response.status_code}): "
            f"{session_response.text[:300]}"
        )
    upload_url = session_response.headers.get("Location") or session_response.headers.get("location")
    if not upload_url:
        raise UploadError("YouTube resumable session response had no Location header")

    try:
        with video_path.open("rb") as handle:
            upload_response = requests.put(
                upload_url,
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Length": str(size),
                },
                data=handle,
                timeout=(30, 1800),
            )
    except requests.RequestException as exc:
        raise UploadError(f"YouTube video upload failed: {str(exc)[:200]}") from exc
    if upload_response.status_code not in (200, 201):
        raise UploadError(
            f"YouTube resumable session failed (HTTP {upload_response.status_code}): "
            f"{session_response.text[:300]}"
        )
    try:
        video_id = str(upload_response.json()["id"])
    except Exception as exc:
        raise UploadError(f"YouTube upload response had no video id: {exc}") from exc
    url = YOUTUBE_SHORTS_URL.format(video_id=video_id)
    log.info("[UPLOAD] YouTube Short published: id=%s privacy=%s url=%s", video_id, privacy, url)
    return UploadResult(
        platform="youtube",
        status="uploaded",
        video_id=video_id,
        url=url,
        detail=f"privacy={privacy}",
        dry_run=False,
    )


def _graph_base(env: Mapping[str, str] | None) -> tuple[str, str]:
    version = _get_env(env, "IG_GRAPH_API_VERSION", DEFAULT_GRAPH_VERSION)
    if not version.startswith("v"):
        version = "v" + version
    base = _get_env(env, "IG_GRAPH_BASE_URL", DEFAULT_GRAPH_BASE_URL).rstrip("/")
    return base, version


def _poll_settings(env: Mapping[str, str] | None) -> tuple[int, float]:
    attempts = max(1, int(_get_env(env, "IG_POLL_ATTEMPTS", "30") or "30"))
    interval = max(0.0, float(_get_env(env, "IG_POLL_INTERVAL", "10") or "10"))
    return attempts, interval


def upload_instagram(
    video_path: str | Path,
    metadata: UploadMetadata,
    public_url: str | None,
    settings: Settings,
    env: Mapping[str, str] | None = None,
) -> UploadResult:
    """Publish a Reel through the Instagram Graph API, or log a dry run."""
    video_path = Path(video_path)
    size = video_path.stat().st_size
    missing = missing_credentials("instagram", env)
    if settings.dry_run or missing:
        reason = "DRY_RUN=1" if settings.dry_run else "missing secrets: " + ", ".join(missing)
        log.info(
            "[DRY_RUN] Instagram: no upload (%s). Would publish Reel via Graph API: file=%s "
            "(%d bytes), caption=%d chars, public_url=<temporary GitHub release asset, "
            "deleted after upload>",
            reason,
            video_path.name,
            size,
            len(metadata.caption),
        )
        return UploadResult(
            platform="instagram", status="dry_run", detail=reason, dry_run=True
        )

    if not public_url:
        raise UploadError("Instagram upload needs a public video URL (temporary release asset)")
    access_token = _get_env(env, "INSTAGRAM_ACCESS_TOKEN")
    ig_user_id = _get_env(env, "INSTAGRAM_BUSINESS_ACCOUNT_ID")
    graph_base, version = _graph_base(env)
    base = f"{graph_base}/{version}"
    auth_headers = {"Authorization": f"Bearer {access_token}"}

    try:
        create_response = requests.post(
            f"{base}/{ig_user_id}/media",
            headers=auth_headers,
            data={
                "media_type": "REELS",
                "video_url": public_url,
                "caption": metadata.caption,
                "share_to_feed": "true",
            },
            timeout=60,
        )
    except requests.RequestException as exc:
        raise UploadError(f"Instagram container request failed: {str(exc)[:200]}") from exc
    if create_response.status_code != 200:
        raise UploadError(
            f"Instagram container create failed (HTTP {create_response.status_code}): "
            f"{create_response.text[:300]}"
        )
    try:
        creation_id = str(create_response.json()["id"])
    except Exception as exc:
        raise UploadError(f"Instagram container response had no id: {exc}") from exc

    attempts, interval = _poll_settings(env)
    status = "IN_PROGRESS"
    for attempt in range(1, attempts + 1):
        try:
            status_response = requests.get(
                f"{base}/{creation_id}",
                headers=auth_headers,
                params={"fields": "status_code,status"},
                timeout=40,
            )
        except requests.RequestException as exc:
            if attempt >= attempts:
                raise UploadError(f"Instagram status poll failed: {str(exc)[:200]}") from exc
            time.sleep(interval)
            continue
        if status_response.status_code != 200:
            raise UploadError(
                f"Instagram status poll failed (HTTP {status_response.status_code}): "
                f"{status_response.text[:300]}"
            )
        payload = status_response.json()
        status = str(payload.get("status_code") or "").upper()
        if status in {"FINISHED", "PUBLISHED"}:
            break
        if status in {"ERROR", "EXPIRED"}:
            raise UploadError(
                f"Instagram Reel processing failed: status_code={status} "
                f"status={payload.get('status', '')}"
            )
        if attempt < attempts:
            time.sleep(interval)
    else:
        raise UploadError(
            f"Instagram Reel was not ready after {attempts} polls (last status {status or 'unknown'})"
        )

    try:
        publish_response = requests.post(
            f"{base}/{ig_user_id}/media_publish",
            headers=auth_headers,
            data={"creation_id": creation_id},
            timeout=60,
        )
    except requests.RequestException as exc:
        raise UploadError(f"Instagram publish request failed: {str(exc)[:200]}") from exc
    if publish_response.status_code != 200:
        raise UploadError(
            f"Instagram publish failed (HTTP {publish_response.status_code}): "
            f"{publish_response.text[:300]}"
        )
    try:
        media_id = str(publish_response.json()["id"])
    except Exception as exc:
        raise UploadError(f"Instagram publish response had no id: {exc}") from exc

    permalink: str | None = None
    try:
        permalink_response = requests.get(
            f"{base}/{ig_user_id}/media/{media_id}",
            headers=auth_headers,
            params={"fields": "permalink"},
            timeout=30,
        )
        if permalink_response.status_code == 200:
            permalink = permalink_response.json().get("permalink")
    except Exception:
        permalink = None
    log.info("[UPLOAD] Instagram Reel published: id=%s url=%s", media_id, permalink or "(permalink unavailable)")
    return UploadResult(
        platform="instagram",
        status="uploaded",
        video_id=media_id,
        url=permalink,
        detail="published via Graph API Reels",
        dry_run=False,
    )


def upload_all(
    video_path: str | Path,
    metadata: UploadMetadata,
    settings: Settings,
    env: Mapping[str, str] | None = None,
    *,
    release_store_factory: Callable[..., GitHubReleaseStore] = GitHubReleaseStore,
) -> UploadOutcome:
    """Upload to both platforms, keep going if one fails, always clean the asset."""
    video_path = Path(video_path)
    results: list[UploadResult] = []
    errors: list[str] = []

    try:
        results.append(upload_youtube(video_path, metadata, settings, env))
    except Exception as exc:
        message = f"YouTube upload failed: {exc}"
        log.error("%s", message)
        errors.append(message)
        results.append(
            UploadResult(platform="youtube", status="failed", detail=str(exc)[:300], dry_run=False)
        )

    missing_ig = missing_credentials("instagram", env)
    if settings.dry_run or missing_ig:
        try:
            results.append(upload_instagram(video_path, metadata, None, settings, env))
        except Exception as exc:
            message = f"Instagram dry-run failed: {exc}"
            log.error("%s", message)
            errors.append(message)
            results.append(
                UploadResult(platform="instagram", status="failed", detail=str(exc)[:300], dry_run=False)
            )
    else:
        token = _get_env(env, "GITHUB_TOKEN")
        repo = _get_env(env, "GITHUB_REPOSITORY")
        asset: ReleaseAsset | None = None
        store: Any = None
        try:
            if not token or not repo:
                raise UploadError(
                    "real Instagram upload needs GITHUB_TOKEN and GITHUB_REPOSITORY "
                    "(provided automatically by GitHub Actions)"
                )
            store = release_store_factory(token, repo)
            asset = store.create_and_upload(video_path)
            log.info("Using temporary public asset URL for Instagram (will be deleted after upload)")
            results.append(upload_instagram(video_path, metadata, asset.public_url, settings, env))
        except Exception as exc:
            base_message = str(exc)
            # Asset URLs are public by design, but keep logs short.
            if "releases/download" in base_message:
                base_message = "temporary release asset request failed"
            message = f"Instagram upload failed: {base_message}"
            log.error("%s", message)
            errors.append(message)
            results.append(
                UploadResult(
                    platform="instagram", status="failed", detail=base_message[:300], dry_run=False
                )
            )
        finally:
            if asset is not None and store is not None:
                try:
                    store.delete(asset)
                except Exception as exc:
                    log.warning("[CLEANUP] release cleanup raised: %s", exc)

    return UploadOutcome(results=results, errors=errors)
