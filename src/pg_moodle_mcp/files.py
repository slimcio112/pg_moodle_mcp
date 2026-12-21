"""Text extraction for course files downloaded from Moodle (PDF, plain text, HTML)."""

from __future__ import annotations

import io
from typing import Any

from pg_moodle_mcp.html_utils import html_to_text

TEXT_EXTENSIONS = {
    ".txt", ".md", ".tex", ".bib", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml",
    ".py", ".m", ".r", ".jl", ".c", ".h", ".cpp", ".hpp", ".java", ".js", ".ts", ".sql",
    ".ipynb", ".sh", ".log",
}


def _ext(filename: str) -> str:
    name = filename.lower()
    return name[name.rfind("."):] if "." in name else ""


def _decode_text(content: bytes) -> str:
    for enc in ("utf-8-sig", "cp1250", "latin-1"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="replace")


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def extract_text(
    content: bytes,
    *,
    content_type: str,
    filename: str,
    page_from: int | None = None,
    page_to: int | None = None,
    max_chars: int = 30000,
) -> dict[str, Any]:
    """Return {'kind', 'text', 'truncated', ...} for a downloaded file."""
    ext = _ext(filename)
    size = len(content)

    if content_type == "application/pdf" or ext == ".pdf" or content.startswith(b"%PDF"):
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(content))
        total = len(reader.pages)
        start = max(1, page_from or 1)
        end = min(total, page_to or total)
        parts: list[str] = []
        for idx in range(start - 1, end):
            page_text = (reader.pages[idx].extract_text() or "").strip()
            parts.append(f"--- strona {idx + 1} ---\n{page_text}")
        text, truncated = _truncate("\n\n".join(parts), max_chars)
        result: dict[str, Any] = {
            "kind": "pdf",
            "size_bytes": size,
            "page_count": total,
            "pages_returned": [start, end] if total else [],
            "text": text,
            "truncated": truncated,
        }
        if total and not text.replace("-", "").replace("strona", "").strip(" \n0123456789"):
            result["note"] = (
                "No extractable text - the PDF is probably a scan (images only). "
                "Ask the user to open it themselves."
            )
        return result

    if content_type in {"text/html", "application/xhtml+xml"} or ext in {".html", ".htm"}:
        text, truncated = _truncate(html_to_text(_decode_text(content)) or "", max_chars)
        return {"kind": "html", "size_bytes": size, "text": text, "truncated": truncated}

    if content_type.startswith("text/") or ext in TEXT_EXTENSIONS:
        text, truncated = _truncate(_decode_text(content), max_chars)
        return {"kind": "text", "size_bytes": size, "text": text, "truncated": truncated}

    return {
        "kind": "binary",
        "size_bytes": size,
        "content_type": content_type or "unknown",
        "text": "",
        "truncated": False,
        "note": (
            "This file type cannot be read as text by this server "
            "(e.g. images, .docx, .pptx, archives). Ask the user to open it."
        ),
    }
