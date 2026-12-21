"""Authentication helpers for obtaining a Moodle Web Service token via Moja PG SSO (eNauczanie PG)."""

from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

from pg_moodle_mcp.config import DEFAULT_MOODLE_URL


@dataclass(frozen=True)
class ParsedMobileToken:
    """Decoded payload from a moodlemobile://token=... SSO redirect URL."""

    signature: str
    wstoken: str
    privatetoken: str | None = None


def build_mobile_launch_url(
    moodle_url: str = DEFAULT_MOODLE_URL,
    *,
    passport: str | None = None,
    service: str = "moodle_mobile_app",
    urlscheme: str = "moodlemobile",
    confirmed: bool = True,
) -> tuple[str, str]:
    """Build the Moodle Mobile SSO launch URL and return (launch_url, passport).

    Setting `confirmed=True` instructs Moodle's launch.php to render an HTML page
    containing a clickable `<a id="launchapp" href="moodlemobile://token=...">` link
    rather than firing a raw HTTP `Location: moodlemobile://...` redirect that desktop
    browsers fail to open when the Moodle app is not installed.
    """
    base = moodle_url.rstrip("/")
    nonce = passport or secrets.token_hex(16)
    params: dict[str, str] = {
        "service": service,
        "passport": nonce,
        "urlscheme": urlscheme,
    }
    if confirmed:
        params["confirmed"] = "1"
    query = urlencode(params)
    return f"{base}/admin/tool/mobile/launch.php?{query}", nonce


def decode_mobile_token_input(
    raw_input: str,
    *,
    expected_moodle_url: str | None = None,
    expected_passport: str | None = None,
) -> ParsedMobileToken:
    """Parse either a `moodlemobile://token=<base64>` URI or a raw `wstoken`.

    If `expected_moodle_url` and `expected_passport` are provided for a mobile callback
    URI, validates Moodle's `md5(wwwroot + passport)` signature when present.
    """
    text = raw_input.strip().strip("'\"")
    if not text:
        raise ValueError("Empty token input.")

    # Accepted forms:
    #   1. moodlemobile://token=<base64>         (Location header / link from launch.php)
    #   2. <base64>                              (just the part after token=)
    #   3. <signature>:::<wstoken>[:::<private>] (already decoded, e.g. via atob())
    #   4. <wstoken>                             (raw 32-char hex token)
    decoded: str | None = None
    if "://token=" in text:
        b64_part = text.split("://token=", 1)[1].strip().split()[0].strip("'\"")
        decoded = _b64decode_text(b64_part)
        if decoded is None:
            raise ValueError("Could not base64-decode mobile token payload.")
    elif ":::" in text:
        decoded = text
    elif not _looks_like_hex_token(text):
        candidate = _b64decode_text(text)
        if candidate and ":::" in candidate:
            decoded = candidate

    if decoded is not None:
        parts = decoded.split(":::")
        if len(parts) < 2 or not parts[1].strip():
            raise ValueError(
                "Decoded mobile token payload did not contain expected 'signature:::token' format."
            )

        signature = parts[0].strip()
        wstoken = parts[1].strip()
        privatetoken = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else None

        if expected_moodle_url and expected_passport and signature:
            base = expected_moodle_url.rstrip("/")
            valid_sigs = {
                hashlib.md5(f"{base}{expected_passport}".encode()).hexdigest(),
                hashlib.md5(f"{base}/{expected_passport}".encode()).hexdigest(),
            }
            if signature not in valid_sigs:
                raise ValueError(
                    "Mobile token passport signature mismatch. Make sure you pasted the link "
                    "from the launch URL printed in this session."
                )

        return ParsedMobileToken(
            signature=signature,
            wstoken=wstoken,
            privatetoken=privatetoken,
        )

    # Otherwise treat as a raw Moodle wstoken (typically 32 hex chars)
    if any(ch.isspace() for ch in text) or len(text) < 16:
        raise ValueError(
            "Input does not look like a 'moodlemobile://token=...' link or a valid wstoken."
        )
    return ParsedMobileToken(signature="", wstoken=text, privatetoken=None)


def _looks_like_hex_token(text: str) -> bool:
    return len(text) >= 16 and all(ch in "0123456789abcdefABCDEF" for ch in text)


def _b64decode_text(b64_part: str) -> str | None:
    padding = (-len(b64_part)) % 4
    try:
        return base64.b64decode(b64_part + ("=" * padding), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
