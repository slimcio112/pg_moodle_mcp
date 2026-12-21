"""Tests for safe course file downloads and text extraction."""

from __future__ import annotations

import httpx
import pytest
import respx

from pg_moodle_mcp.files import extract_text
from pg_moodle_mcp.moodle import MoodleAccessError, MoodleClient

BASE = "https://enauczanie.pg.edu.pl/2025"


def _client() -> MoodleClient:
    return MoodleClient(base_url=BASE, token="secrettoken1234567890", cache_ttl=0)


async def test_file_url_rewritten_to_webservice_endpoint() -> None:
    client = _client()
    url = client._to_webservice_file_url(f"{BASE}/pluginfile.php/123/mod_resource/content/1/w1.pdf")
    assert url == f"{BASE}/webservice/pluginfile.php/123/mod_resource/content/1/w1.pdf"
    await client.aclose()


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example.com/2025/webservice/pluginfile.php/1/x.pdf",
        "http://enauczanie.pg.edu.pl/2025/webservice/pluginfile.php/1/x.pdf",
        f"{BASE}/login/index.php",
        "https://enauczanie.pg.edu.pl/2024/webservice/pluginfile.php/1/x.pdf",
    ],
)
async def test_foreign_or_non_file_urls_are_refused(bad_url: str) -> None:
    client = _client()
    with pytest.raises(MoodleAccessError):
        client._to_webservice_file_url(bad_url)
    await client.aclose()


async def test_download_sends_token_only_to_moodle() -> None:
    client = _client()
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(f"{BASE}/webservice/pluginfile.php/1/mod_resource/content/1/notes.txt").mock(
            return_value=httpx.Response(200, text="Twierdzenie Hahna-Banacha", headers={"content-type": "text/plain"})
        )
        content, ctype = await client.download_file(f"{BASE}/pluginfile.php/1/mod_resource/content/1/notes.txt")
    assert content.decode() == "Twierdzenie Hahna-Banacha"
    assert ctype == "text/plain"
    assert route.calls[0].request.url.params["token"] == "secrettoken1234567890"
    await client.aclose()


def test_extract_text_pdf() -> None:
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    res = extract_text(buf.getvalue(), content_type="application/pdf", filename="a.pdf")
    assert res["kind"] == "pdf"
    assert res["page_count"] == 1


def test_extract_text_binary_and_text() -> None:
    assert extract_text(b"\x89PNG...", content_type="image/png", filename="x.png")["kind"] == "binary"
    res = extract_text("zażółć".encode(), content_type="", filename="lista.tex")
    assert res["kind"] == "text" and res["text"] == "zażółć"
