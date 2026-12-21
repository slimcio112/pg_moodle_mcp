"""Configuration management for pg-moodle-mcp (eNauczanie PG)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

DEFAULT_MOODLE_URL = "https://enauczanie.pg.edu.pl/2025"
DEFAULT_CONFIG_DIR = Path.home() / ".config" / "pg-moodle-mcp"
DEFAULT_CONFIG_FILE = DEFAULT_CONFIG_DIR / "config.json"
DEFAULT_STATE_FILE = DEFAULT_CONFIG_DIR / "state.json"
# Project root when installed in editable/dev mode (src layout): <root>/src/pg_moodle_mcp/config.py
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def resolve_dotenv_path(explicit: Path | None = None) -> Path:
    """Find the .env file: explicit path > $PG_MOODLE_ENV_FILE > ./.env > <project root>/.env.

    MCP clients such as Claude Desktop start the server with an arbitrary working
    directory, so falling back to the project root keeps stdio mode working without
    hardcoding any absolute (Windows- or Linux-specific) path in the code.
    """
    if explicit is not None:
        return explicit.expanduser()
    env_override = os.environ.get("PG_MOODLE_ENV_FILE", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file():
        return cwd_env
    return PROJECT_ROOT / ".env"


def upsert_dotenv(dotenv_path: Path, values: dict[str, str]) -> Path:
    """Set KEY=value lines in a .env file, keeping all other lines and comments intact."""
    dotenv_path.parent.mkdir(parents=True, exist_ok=True)
    lines = (
        dotenv_path.read_text(encoding="utf-8").splitlines() if dotenv_path.is_file() else []
    )
    remaining = dict(values)
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    for key, val in remaining.items():
        out.append(f"{key}={val}")
    dotenv_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        os.chmod(dotenv_path, 0o600)
    except OSError:
        pass
    return dotenv_path


def _load_dotenv(dotenv_path: Path) -> dict[str, str]:
    """Minimal .env parser without extra dependencies."""
    values: dict[str, str] = {}
    if not dotenv_path.is_file():
        return values
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        values[key] = val
    return values


def _load_json_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def save_token_config(
    token: str,
    moodle_url: str = DEFAULT_MOODLE_URL,
    config_path: Path | None = None,
) -> Path:
    """Persist Moodle token to a 0600 config file."""
    path = config_path or DEFAULT_CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _load_json_config(path)
    existing["moodle_url"] = moodle_url.rstrip("/")
    existing["moodle_token"] = token.strip()
    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


class Settings(BaseModel):
    """Runtime settings for the eNauczanie PG MCP server."""

    moodle_url: str = Field(default=DEFAULT_MOODLE_URL)
    moodle_token: str = Field(default="")
    mcp_api_key: str = Field(default="")
    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8000)
    mcp_path: str = Field(default="/mcp")
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)
    cache_ttl_seconds: float = Field(default=45.0)
    request_timeout_seconds: float = Field(default=25.0)
    max_concurrency: int = Field(default=5)
    state_file: Path = Field(default=DEFAULT_STATE_FILE)

    @classmethod
    def load(
        cls,
        *,
        dotenv_path: Path | None = None,
        config_path: Path | None = None,
    ) -> Settings:
        """Load settings with precedence: environment > .env > config.json > defaults."""
        cfg_path = config_path or Path(
            os.environ.get("PG_MOODLE_CONFIG_FILE", str(DEFAULT_CONFIG_FILE))
        )
        file_cfg = _load_json_config(cfg_path)
        dotenv_vals = _load_dotenv(resolve_dotenv_path(dotenv_path))

        def get_str(env_key: str, cfg_key: str, default: str = "") -> str:
            if env_key in os.environ and os.environ[env_key] != "":
                return os.environ[env_key].strip()
            if env_key in dotenv_vals and dotenv_vals[env_key] != "":
                return dotenv_vals[env_key].strip()
            val = file_cfg.get(cfg_key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            return default

        def get_list(env_key: str, cfg_key: str) -> list[str]:
            raw = get_str(env_key, cfg_key, "")
            if raw:
                return [item.strip() for item in raw.split(",") if item.strip()]
            val = file_cfg.get(cfg_key)
            if isinstance(val, list):
                return [str(x).strip() for x in val if str(x).strip()]
            return []

        moodle_url = get_str("MOODLE_URL", "moodle_url", DEFAULT_MOODLE_URL).rstrip("/")
        state_raw = get_str("PG_MOODLE_STATE_FILE", "state_file", str(DEFAULT_STATE_FILE))
        mcp_path = get_str("MCP_PATH", "mcp_path", "/mcp")
        if not mcp_path.startswith("/"):
            mcp_path = f"/{mcp_path}"

        return cls(
            moodle_url=moodle_url,
            moodle_token=get_str("MOODLE_TOKEN", "moodle_token", ""),
            mcp_api_key=get_str("MCP_API_KEY", "mcp_api_key", ""),
            host=get_str("MCP_HOST", "host", "127.0.0.1"),
            port=int(get_str("MCP_PORT", "port", "8000")),
            mcp_path=mcp_path,
            allowed_hosts=get_list("MCP_ALLOWED_HOSTS", "allowed_hosts"),
            allowed_origins=get_list("MCP_ALLOWED_ORIGINS", "allowed_origins"),
            cache_ttl_seconds=float(get_str("MOODLE_CACHE_TTL", "cache_ttl_seconds", "45")),
            request_timeout_seconds=float(
                get_str("MOODLE_TIMEOUT", "request_timeout_seconds", "25")
            ),
            max_concurrency=max(1, int(get_str("MOODLE_MAX_CONCURRENCY", "max_concurrency", "5"))),
            state_file=Path(state_raw).expanduser(),
        )
