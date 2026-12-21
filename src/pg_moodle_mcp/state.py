"""Lightweight local state storage (e.g. last-checked timestamp for 'what's new')."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class StateStore:
    """Persists small local-only metadata without mutating anything on Moodle."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def get_last_checked(self) -> int | None:
        val = self._read().get("last_checked_ts")
        return int(val) if isinstance(val, (int, float)) and val > 0 else None

    def set_last_checked(self, ts: int | None = None) -> int:
        now = int(ts if ts is not None else time.time())
        data = self._read()
        data["last_checked_ts"] = now
        self._write(data)
        return now
