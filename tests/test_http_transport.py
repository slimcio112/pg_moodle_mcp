"""Tests for Streamable HTTP transport, LAN Host headers, /health, and Bearer auth."""

from __future__ import annotations

from pathlib import Path

import httpx

from pg_moodle_mcp.config import Settings
from pg_moodle_mcp.server import build_http_app


async def test_http_health_and_bearer_auth_on_lan(tmp_path: Path) -> None:
    settings = Settings(
        moodle_token="dummy-moodle-token-123456",
        mcp_api_key="lan-secret-api-key",
        host="0.0.0.0",
        port=8000,
        mcp_path="/mcp",
        state_file=tmp_path / "state.json",
    )
    app = build_http_app(settings, stateless_http=True)

    # Trigger Starlette lifespan so StreamableHTTPSessionManager task group is active
    async with app.app.router.lifespan_context(app.app):  # type: ignore[attr-defined]
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://192.168.1.50:8000",
        ) as client:
            # 1. /health is accessible without Bearer token
            health = await client.get("/health")
            assert health.status_code == 200
            body = health.json()
            assert body["status"] == "ok"
            assert body["read_only"] is True
            assert body["token_configured"] is True

            # 2. /mcp without Authorization header -> 401
            unauth = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert unauth.status_code == 401

            # 3. /mcp with wrong Bearer token -> 401
            wrong = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                headers={
                    "Authorization": "Bearer wrong-key",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert wrong.status_code == 401

            # 4. /mcp with valid Bearer token & LAN Host header succeeds
            init_resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "0.1.0"},
                    },
                },
                headers={
                    "Authorization": "Bearer lan-secret-api-key",
                    "Accept": "application/json, text/event-stream",
                },
            )
            assert init_resp.status_code == 200
            assert "pg-moodle-mcp" in init_resp.text


async def test_http_tunnel_allowed_hosts_and_wildcard(tmp_path: Path) -> None:
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "openai-mcp", "version": "1.0.0"},
        },
    }
    headers = {
        "Authorization": "Bearer tunnel-secret-key",
        "Accept": "application/json, text/event-stream",
    }

    # Explicit tunnel hostname allowed even when bound to 127.0.0.1
    settings = Settings(
        moodle_token="dummy-moodle-token-123456",
        mcp_api_key="tunnel-secret-key",
        host="127.0.0.1",
        port=8000,
        allowed_hosts=["moodle-mcp.example.com"],
        state_file=tmp_path / "state.json",
    )
    app = build_http_app(settings, stateless_http=True)
    async with app.app.router.lifespan_context(app.app):  # type: ignore[attr-defined]
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://moodle-mcp.example.com"
        ) as client:
            ok = await client.post("/mcp", json=init_payload, headers=headers)
            assert ok.status_code == 200

        async with httpx.AsyncClient(
            transport=transport, base_url="https://evil.example.com"
        ) as client:
            blocked = await client.post("/mcp", json=init_payload, headers=headers)
            assert blocked.status_code == 421

    # Wildcard '*' for quick tunnels (e.g. trycloudflare.com) still requires Bearer auth
    wild_settings = Settings(
        moodle_token="dummy-moodle-token-123456",
        mcp_api_key="tunnel-secret-key",
        host="127.0.0.1",
        port=8000,
        allowed_hosts=["*"],
        state_file=tmp_path / "state2.json",
    )
    wild_app = build_http_app(wild_settings, stateless_http=True)
    async with wild_app.app.router.lifespan_context(wild_app.app):  # type: ignore[attr-defined]
        transport = httpx.ASGITransport(app=wild_app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://random-abc.trycloudflare.com"
        ) as client:
            ok = await client.post("/mcp", json=init_payload, headers=headers)
            assert ok.status_code == 200
            unauth = await client.post(
                "/mcp",
                json=init_payload,
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert unauth.status_code == 401
