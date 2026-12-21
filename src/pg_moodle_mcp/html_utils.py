"""HTML cleaning and timestamp formatting helpers."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

WARSAW_TZ = ZoneInfo("Europe/Warsaw")

_BLOCK_TAGS = {
    "p",
    "div",
    "br",
    "li",
    "tr",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "blockquote",
    "pre",
    "hr",
}


class _PlainTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._current_href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "li":
            self._parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")
        elif tag == "a":
            attr_map = dict(attrs)
            href = attr_map.get("href")
            if href and href.startswith(("http://", "https://")):
                self._current_href = href

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "a" and self._current_href:
            self._parts.append(f" ({self._current_href})")
            self._current_href = None
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        raw = html.unescape(raw)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        collapsed = "\n".join(lines)
        collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
        return collapsed.strip()


def html_to_text(raw_html: str | None, *, max_length: int | None = None) -> str:
    """Convert Moodle HTML content to clean, compact plain text."""
    if not raw_html:
        return ""
    parser = _PlainTextParser()
    parser.feed(raw_html)
    parser.close()
    text = parser.get_text()
    if max_length and len(text) > max_length:
        return text[: max_length - 1].rstrip() + "…"
    return text


def format_timestamp(ts: float | None) -> str | None:
    """Format a Moodle Unix timestamp (seconds) as ISO-8601 in Europe/Warsaw timezone."""
    if not ts:
        return None
    try:
        dt = datetime.fromtimestamp(float(ts), tz=UTC).astimezone(WARSAW_TZ)
        return dt.isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def parse_iso_timestamp(value: str) -> int:
    """Parse an ISO-8601 datetime or date string to Unix timestamp (seconds)."""
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=WARSAW_TZ)
    return int(dt.timestamp())
