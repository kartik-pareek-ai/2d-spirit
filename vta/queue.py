"""FIFO queue of source links, one URL per line.

Lines that are blank or start with ``#`` are comments. The first URL is the
oldest queued link and is the next one processed by the daily run.
"""

from __future__ import annotations

import re
from pathlib import Path

from .fsutil import atomic_write_text

_URL_RE = re.compile(r"^https?://\S+$")


class QueueError(RuntimeError):
    """Raised when the queue file is invalid or changed unexpectedly."""


class LinkQueue:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _read_lines(self) -> list[str]:
        if not self.path.exists():
            return []
        return self.path.read_text(encoding="utf-8").splitlines()

    @staticmethod
    def _validated(line: str, lineno: int) -> str:
        value = line.strip()
        if not _URL_RE.match(value):
            raise QueueError(
                f"{lineno}: expected one http(s) URL per line, got {value[:80]!r}"
            )
        return value

    def links(self) -> list[str]:
        """Return queued links in FIFO order."""
        result: list[str] = []
        for lineno, raw in enumerate(self._read_lines(), start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            result.append(self._validated(stripped, lineno))
        return result

    def peek(self) -> str | None:
        links = self.links()
        return links[0] if links else None

    def remove_first(self, expected: str | None = None) -> str:
        """Remove and return the first link, keeping comments and blank lines.

        If ``expected`` is given and does not match the current first link, the
        file was edited concurrently and nothing is removed.
        """
        lines = self._read_lines()
        for index, raw in enumerate(lines):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            link = self._validated(stripped, index + 1)
            if expected is not None and link != expected.strip():
                raise QueueError(
                    "queue head changed since it was read; refusing to remove a different link"
                )
            del lines[index]
            atomic_write_text(self.path, "\n".join(lines) + ("\n" if lines else ""))
            return link
        raise QueueError("queue is empty")

    def add(self, url: str) -> None:
        url = url.strip()
        if not _URL_RE.match(url):
            raise QueueError(f"not an http(s) URL: {url[:80]!r}")
        lines = self._read_lines()
        lines.append(url)
        atomic_write_text(self.path, "\n".join(lines) + "\n")
