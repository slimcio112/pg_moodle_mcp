"""Tests for CAS UW Moodle Mobile SSO token decoding."""

from __future__ import annotations

import base64
import hashlib

import pytest

from pg_moodle_mcp.auth import build_mobile_launch_url, decode_mobile_token_input


def test_build_mobile_launch_url() -> None:
    url, passport = build_mobile_launch_url(
        "https://enauczanie.pg.edu.pl/2025",
        passport="abc123",
    )
    assert passport == "abc123"
    assert url.startswith("https://enauczanie.pg.edu.pl/2025/admin/tool/mobile/launch.php?")
    assert "service=moodle_mobile_app" in url
    assert "passport=abc123" in url
    assert "urlscheme=moodlemobile" in url
    assert "confirmed=1" in url


def test_decode_mobile_callback_with_valid_signature() -> None:
    base = "https://enauczanie.pg.edu.pl/2025"
    passport = "nonce42"
    sig = hashlib.md5(f"{base}{passport}".encode()).hexdigest()
    payload = base64.b64encode(f"{sig}:::deadbeef0123456789abcdef01234567:::privtok".encode()).decode()

    parsed = decode_mobile_token_input(
        f"moodlemobile://token={payload}",
        expected_moodle_url=base,
        expected_passport=passport,
    )
    assert parsed.signature == sig
    assert parsed.wstoken == "deadbeef0123456789abcdef01234567"
    assert parsed.privatetoken == "privtok"


def test_decode_mobile_callback_rejects_mismatched_signature() -> None:
    payload = base64.b64encode(b"badsignature:::deadbeef0123456789abcdef01234567").decode()
    with pytest.raises(ValueError, match="signature mismatch"):
        decode_mobile_token_input(
            f"moodlemobile://token={payload}",
            expected_moodle_url="https://enauczanie.pg.edu.pl/2025",
            expected_passport="expected_nonce",
        )


def test_decode_raw_wstoken() -> None:
    raw = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    parsed = decode_mobile_token_input(raw)
    assert parsed.wstoken == raw
    assert parsed.privatetoken is None


def test_decode_invalid_input_raises() -> None:
    with pytest.raises(ValueError):
        decode_mobile_token_input("short")
    with pytest.raises(ValueError):
        decode_mobile_token_input("moodlemobile://token=not-valid-base64!!!")


def test_decode_accepts_bare_base64_and_decoded_forms() -> None:
    token = "deadbeef0123456789abcdef01234567"
    payload = base64.b64encode(f"somesig:::{token}".encode()).decode()
    assert decode_mobile_token_input(payload).wstoken == token
    assert decode_mobile_token_input(f"somesig:::{token}").wstoken == token
    assert decode_mobile_token_input(f"moodlemobile://token={payload}").wstoken == token
    assert decode_mobile_token_input(token).wstoken == token
