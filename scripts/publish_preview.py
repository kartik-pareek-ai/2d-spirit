#!/usr/bin/env python3
"""Build the GitHub Pages preview site, keeping samples from the live site."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = "https://kartik-pareek-ai.github.io/video-to-anime"


def fetch(url: str, dest: Path) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            dest.write_bytes(response.read())
        return True
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: publish_preview.py <label> <download_dir> <site_dir>", file=sys.stderr)
        return 2
    label = sys.argv[1]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", label):
        print("invalid label", file=sys.stderr)
        return 1
    download = Path(sys.argv[2])
    site = Path(sys.argv[3])
    samples = site / "samples"
    samples.mkdir(parents=True, exist_ok=True)

    previous: list[str] = []
    manifest_copy = site / "old_manifest.json"
    if fetch(f"{BASE_URL}/samples/manifest.json", manifest_copy):
        try:
            old = json.loads(manifest_copy.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            old = []
        for item in old:
            old_label = str(item.get("label", ""))
            if not re.fullmatch(r"[A-Za-z0-9_-]+", old_label) or old_label == label:
                continue
            mp4_ok = fetch(f"{BASE_URL}/samples/{old_label}.mp4", samples / f"{old_label}.mp4")
            if not mp4_ok:
                continue
            fetch(f"{BASE_URL}/samples/{old_label}.json", samples / f"{old_label}.json")
            previous.append(old_label)
        manifest_copy.unlink(missing_ok=True)

    source = None
    for candidate in (download / "anime.mp4", download / "dist" / "anime.mp4"):
        if candidate.is_file():
            source = candidate
            break
    if source is None:
        print("anime.mp4 not found in artifact", file=sys.stderr)
        return 1
    dest = samples / f"{label}.mp4"
    if shutil.which("ffmpeg"):
        # Keep the published preview light so it loads quickly on phones.
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(source),
                "-vf", "scale=-2:720",
                "-c:v", "libx264", "-preset", "medium", "-crf", "28",
                "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart",
                str(dest),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        shutil.copyfile(source, dest)
    report = download / "report.json"
    if report.is_file():
        shutil.copyfile(report, samples / f"{label}.json")

    labels = [label] + previous
    manifest = [
        {"label": name, "url": f"samples/{name}.mp4", "report": f"samples/{name}.json"}
        for name in labels
    ]
    (samples / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    links = "".join(
        f'<li><a href="samples/{name}.mp4">{name}</a></li>' for name in labels
    )
    html = (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<title>Video to Anime previews</title>\n"
        "<style>body{margin:0;background:#111;color:#eee;font-family:system-ui,sans-serif;"
        "text-align:center}video{max-height:85vh;max-width:100%;margin:0 auto;display:block}"
        "a{color:#8cf}ul{list-style:none;padding:0}</style>\n</head>\n<body>\n"
        f'<video src="samples/{label}.mp4" controls autoplay muted playsinline></video>\n'
        f'<p><a href="samples/{label}.mp4">Open video directly</a> | '
        f'<a href="samples/{label}.json">Report</a></p>\n'
        f"<ul>{links}</ul>\n</body>\n</html>\n"
    )
    (site / "index.html").write_text(html, encoding="utf-8")
    print("published", label, "keeping", previous)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
