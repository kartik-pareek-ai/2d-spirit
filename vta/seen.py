"""Persistent set of already-used source keys (seen.json)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .fsutil import atomic_write_json


class SeenStore:
    """Dedupe store for stock candidates (``pexels:<id>`` / ``pixabay:<id>``)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.keys: set[str] = self._load()

    def _load(self) -> set[str]:
        if not self.path.exists():
            return set()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read seen file {self.path}: {exc}") from exc
        keys = data.get("keys", []) if isinstance(data, dict) else []
        if not isinstance(keys, list):
            raise ValueError(f"seen file {self.path} has a non-list 'keys' field")
        return {str(item) for item in keys}

    def __contains__(self, key: str) -> bool:
        return key in self.keys

    def __len__(self) -> int:
        return len(self.keys)

    def add(self, key: str) -> bool:
        """Add a key; return True when it was new."""
        key = key.strip()
        if not key or key in self.keys:
            return False
        self.keys.add(key)
        return True

    def save(self) -> None:
        payload = {
            "updated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "keys": sorted(self.keys),
        }
        atomic_write_json(self.path, payload)
