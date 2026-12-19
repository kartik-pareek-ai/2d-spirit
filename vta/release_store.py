"""Temporary GitHub release assets used as a public URL for Instagram Reels."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

log = logging.getLogger("vta.release")


class ReleaseError(RuntimeError):
    """Raised when a temporary release/asset cannot be created or uploaded."""


@dataclass(frozen=True)
class ReleaseAsset:
    release_id: int
    tag: str
    asset_name: str
    public_url: str
    asset_id: int | None = None


def _short_body(response: Any) -> str:
    text = getattr(response, "text", "") or ""
    return " ".join(str(text).split())[:300]


class GitHubReleaseStore:
    """Create a prerelease, upload one MP4 asset, then delete both afterwards."""

    def __init__(
        self,
        token: str,
        repo: str | None,
        *,
        api_base: str = "https://api.github.com",
        uploads_base: str = "https://uploads.github.com",
        run_id: str | None = None,
        headers: dict[str, str] | None = None,
    ):
        if not token or not str(token).strip():
            raise ReleaseError("GitHub token is required for temporary release assets")
        if not repo or "/" not in str(repo):
            raise ReleaseError("GITHUB_REPOSITORY must look like 'owner/repo'")
        self.token = str(token).strip()
        self.repo = str(repo).strip().strip("/")
        self.api_base = api_base.rstrip("/")
        self.uploads_base = uploads_base.rstrip("/")
        self.run_id = run_id or str(os.environ.get("GITHUB_RUN_ID", "") or "local")
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "video-to-anime/1.0",
        }
        if headers:
            self.headers.update(headers)

    def create_and_upload(
        self, video_path: str | Path, *, asset_name: str = "video.mp4"
    ) -> ReleaseAsset:
        video_path = Path(video_path)
        if not video_path.exists() or video_path.stat().st_size == 0:
            raise ReleaseError(f"video for release upload is missing or empty: {video_path}")
        size = video_path.stat().st_size
        tag = f"upload-{self.run_id}-{int(time.time())}"

        created = requests.post(
            f"{self.api_base}/repos/{self.repo}/releases",
            headers=self.headers,
            json={
                "tag_name": tag,
                "name": f"Temporary upload {tag}",
                "body": "Temporary public video used for an Instagram Reel. Deleted after upload.",
                "draft": False,
                "prerelease": True,
            },
            timeout=60,
        )
        if getattr(created, "status_code", 0) != 201:
            raise ReleaseError(
                f"GitHub release create failed (HTTP {getattr(created, 'status_code', '?')}): "
                f"{_short_body(created)}"
            )
        try:
            release_id = int(created.json()["id"])
        except Exception as exc:
            raise ReleaseError(f"GitHub release response had no id: {exc}") from exc

        asset: ReleaseAsset | None = None
        try:
            with video_path.open("rb") as handle:
                uploaded = requests.post(
                    f"{self.uploads_base}/repos/{self.repo}/releases/{release_id}/assets"
                    f"?name={quote(asset_name)}",
                    headers={
                        **self.headers,
                        "Content-Type": "video/mp4",
                        "Content-Length": str(size),
                    },
                    data=handle,
                    timeout=(30, 1200),
                )
            if getattr(uploaded, "status_code", 0) != 201:
                raise ReleaseError(
                    f"GitHub release asset upload failed (HTTP {getattr(uploaded, 'status_code', '?')}): "
                    f"{_short_body(uploaded)}"
                )
            payload = uploaded.json()
            public_url = str(
                payload.get("browser_download_url")
                or f"https://github.com/{self.repo}/releases/download/{tag}/{asset_name}"
            )
            asset_id = payload.get("id")
            asset = ReleaseAsset(
                release_id=release_id,
                tag=tag,
                asset_name=asset_name,
                public_url=public_url,
                asset_id=int(asset_id) if asset_id is not None else None,
            )
            log.info("Temporary release asset ready: %s (release %s)", tag, release_id)
            return asset
        except Exception:
            # Do not leave a half-created public release behind.
            self.delete(ReleaseAsset(release_id=release_id, tag=tag, asset_name=asset_name, public_url=""))
            raise

    def delete(self, asset: ReleaseAsset) -> bool:
        """Delete the release and its tag; never raises."""
        ok = True
        try:
            response = requests.delete(
                f"{self.api_base}/repos/{self.repo}/releases/{asset.release_id}",
                headers=self.headers,
                timeout=60,
            )
            if getattr(response, "status_code", 0) not in (200, 204, 404):
                ok = False
                log.warning(
                    "[CLEANUP] GitHub release delete returned HTTP %s: %s",
                    getattr(response, "status_code", "?"),
                    _short_body(response),
                )
        except Exception as exc:
            ok = False
            log.warning("[CLEANUP] GitHub release delete failed: %s", exc)
        try:
            response = requests.delete(
                f"{self.api_base}/repos/{self.repo}/git/refs/tags/{quote(asset.tag, safe='')}",
                headers=self.headers,
                timeout=60,
            )
            if getattr(response, "status_code", 0) not in (204, 404, 422):
                ok = False
                log.warning(
                    "[CLEANUP] GitHub tag delete returned HTTP %s: %s",
                    getattr(response, "status_code", "?"),
                    _short_body(response),
                )
        except Exception as exc:
            ok = False
            log.warning("[CLEANUP] GitHub tag delete failed: %s", exc)
        if ok:
            log.info("[CLEANUP] Deleted temporary release asset %s (%s)", asset.asset_name, asset.tag)
        return ok
