"""Command-line interface for pg-moodle-mcp."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import secrets
import sys
import webbrowser
from pathlib import Path

import uvicorn

from pg_moodle_mcp import __version__
from pg_moodle_mcp.auth import build_mobile_launch_url, decode_mobile_token_input
from pg_moodle_mcp.config import (
    DEFAULT_MOODLE_URL,
    Settings,
    resolve_dotenv_path,
    upsert_dotenv,
)
from pg_moodle_mcp.moodle import READ_ONLY_FUNCTIONS, MoodleClient, MoodleError
from pg_moodle_mcp.server import build_http_app, build_mcp_server


async def _verify_token(moodle_url: str, token: str) -> tuple[dict, set[str]]:
    async with MoodleClient(base_url=moodle_url, token=token, cache_ttl=0) as client:
        info = await client.get_site_info(bypass_cache=True)
        enabled = await client.get_enabled_functions()
        return info, enabled


def _cmd_login(args: argparse.Namespace) -> int:
    dotenv_path = resolve_dotenv_path(Path(args.env_file) if args.env_file else None)
    settings = Settings.load(dotenv_path=dotenv_path)
    moodle_url = (args.moodle_url or settings.moodle_url or DEFAULT_MOODLE_URL).rstrip("/")
    launch_url, passport = build_mobile_launch_url(moodle_url)

    print(f"Logowanie do eNauczanie PG ({moodle_url})")
    print("-" * 70)
    print("  1. Zaloguj się w przeglądarce na eNauczanie PG przez Moja PG:")
    print(f"     {moodle_url}/")
    print("  2. W tej samej przeglądarce otwórz (najlepiej z otwartym F12 -> Network,")
    print("     zaznaczone 'Persist Logs' / 'Preserve log'):")
    print(f"\n     {launch_url}\n")
    print("  3. Skopiuj link 'moodlemobile://token=...'. Znajdziesz go:")
    print("     - na stronie potwierdzenia (prawy klik na link -> Kopiuj adres), albo")
    print("     - w Network: żądanie launch.php -> Response Headers -> Location.")
    print("     Możesz też wkleić sam ciąg po 'token=' albo wynik atob(...).")
    print("-" * 70)

    if args.open:
        webbrowser.open(launch_url)

    raw_input = args.token_input
    if not raw_input:
        raw_input = getpass.getpass("Wklej link / token (nie będzie widoczny): ")

    try:
        parsed = decode_mobile_token_input(
            raw_input,
            expected_moodle_url=moodle_url,
            # The signature only matches the passport of *this* session's launch URL.
            # If the user reuses a token obtained earlier by hand, skip that check.
            expected_passport=passport if args.strict_passport else None,
        )
    except ValueError as exc:
        print(f"Błąd: {exc}", file=sys.stderr)
        return 1

    print("Sprawdzam token w Moodle...")
    try:
        info, enabled = asyncio.run(_verify_token(moodle_url, parsed.wstoken))
    except MoodleError as exc:
        print(f"Weryfikacja nieudana: {exc}", file=sys.stderr)
        return 1

    supported = READ_ONLY_FUNCTIONS & enabled
    print(f"Zalogowano jako: {info.get('fullname')} (userid={info.get('userid')})")
    print(f"Strona: {info.get('sitename')} (Moodle {info.get('release')})")
    print(f"Dostępne funkcje tylko do odczytu: {len(supported)}/{len(READ_ONLY_FUNCTIONS)}")

    if not args.no_save:
        path = upsert_dotenv(
            dotenv_path, {"MOODLE_URL": moodle_url, "MOODLE_TOKEN": parsed.wstoken}
        )
        print(f"Zapisano MOODLE_URL i MOODLE_TOKEN w {path}. Nie udostępniaj tego pliku!")

    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    dotenv_path = Path(args.env_file).expanduser() if args.env_file else None
    settings = Settings.load(dotenv_path=dotenv_path)
    if not settings.moodle_token:
        print(
            "Error: MOODLE_TOKEN is not set. Run `pg-moodle-mcp login` first (or check your .env).",
            file=sys.stderr,
        )
        return 1

    try:
        info, enabled = asyncio.run(_verify_token(settings.moodle_url, settings.moodle_token))
    except MoodleError as exc:
        print(f"Check failed: {exc}", file=sys.stderr)
        return 1

    supported = sorted(READ_ONLY_FUNCTIONS & enabled)
    missing = sorted(READ_ONLY_FUNCTIONS - enabled)

    print(f"Site:     {info.get('sitename')} ({info.get('siteurl')})")
    print(f"Release:  {info.get('release')}")
    print(f"User:     {info.get('fullname')} (userid={info.get('userid')})")
    print(f"Read-only functions available: {len(supported)}/{len(READ_ONLY_FUNCTIONS)}")
    for fn in supported:
        print(f"  [OK]   {fn}")
    for fn in missing:
        print(f"  [MISS] {fn}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dotenv_path = Path(args.env_file).expanduser() if args.env_file else None
    settings = Settings.load(dotenv_path=dotenv_path)
    if args.host:
        settings.host = args.host
    if args.port:
        settings.port = args.port
    if args.path:
        settings.mcp_path = args.path if args.path.startswith("/") else f"/{args.path}"

    if not settings.moodle_token:
        print(
            "Error: MOODLE_TOKEN is not configured. Run `pg-moodle-mcp login` "
            "or set MOODLE_TOKEN in your environment / .env file.",
            file=sys.stderr,
        )
        return 1

    if args.transport == "stdio":
        mcp = build_mcp_server(settings)
        mcp.run(transport="stdio")
        return 0

    is_loopback = settings.host in {"127.0.0.1", "localhost", "::1"}
    exposed_via_tunnel = bool(settings.allowed_hosts)
    if (not is_loopback or exposed_via_tunnel) and not settings.mcp_api_key and not args.allow_unauthenticated:
        print(
            "Refusing to expose HTTP server to LAN/tunnel without MCP_API_KEY.\n"
            "Generate a key with `pg-moodle-mcp gen-key` and set MCP_API_KEY in .env,\n"
            "or pass `--allow-unauthenticated` if you explicitly want an open endpoint.",
            file=sys.stderr,
        )
        return 2

    app = build_http_app(settings, stateless_http=args.stateless)
    auth_mode = "Bearer token enabled" if settings.mcp_api_key else "UNAUTHENTICATED"
    print(
        f"Starting pg-moodle-mcp v{__version__} (read-only) on "
        f"http://{settings.host}:{settings.port}{settings.mcp_path} [{auth_mode}]",
        flush=True,
    )
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=args.log_level.lower(),
    )
    return 0


def _cmd_claude_config(args: argparse.Namespace) -> int:
    """Print a ready-to-paste Claude Desktop `mcpServers` entry for stdio mode."""
    import json
    import shutil

    exe = shutil.which("pg-moodle-mcp") or str(
        Path(sys.executable).with_name("pg-moodle-mcp.exe" if sys.platform == "win32" else "pg-moodle-mcp")
    )
    env_file = resolve_dotenv_path(Path(args.env_file) if args.env_file else None).resolve()
    entry = {
        "mcpServers": {
            "enauczanie-pg": {
                "command": str(Path(exe).resolve()),
                "args": ["serve", "--transport", "stdio", "--env-file", str(env_file)],
            }
        }
    }
    print(json.dumps(entry, indent=2, ensure_ascii=False))
    return 0


def _watch_paths(settings: Settings) -> tuple[Path, Path]:
    base = settings.state_file.parent
    return base / "watch_state.json", base / "watch.log"


def _cmd_watch(args: argparse.Namespace) -> int:
    import os
    from logging.handlers import RotatingFileHandler

    from pg_moodle_mcp.watcher import Notifier, acquire_single_instance_lock, run_watch

    settings = Settings.load(dotenv_path=Path(args.env_file) if args.env_file else None)
    if not settings.moodle_token:
        print("Error: MOODLE_TOKEN is not set. Run `pg-moodle-mcp login` first.", file=sys.stderr)
        return 1
    state_path, log_path = _watch_paths(settings)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    if args.test_notify:
        Notifier(
            ntfy_url=os.environ.get("NTFY_URL", "") or _dotenv_value("NTFY_URL", args.env_file),
            desktop=not args.no_desktop,
        ).send(
            "Test powiadomienia",
            "Jeśli to widzisz, powiadomienia strażnika działają.",
            settings.moodle_url,
        )
        print("Wysłano testowe powiadomienie.")
        return 0

    handlers: list[logging.Handler] = [
        RotatingFileHandler(log_path, maxBytes=512_000, backupCount=2, encoding="utf-8")
    ]
    if sys.stderr is not None and not args.once:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    lock = None
    if not args.once:
        lock = acquire_single_instance_lock()
        if lock is None:
            print("Strażnik już działa w tle (druga kopia nie zostanie uruchomiona).")
            return 0

    interval = args.interval or float(os.environ.get("WATCH_INTERVAL_MINUTES", "") or 15)
    course_ids = [int(x) for x in (args.courses or "").split(",") if x.strip().isdigit()] or None
    notifier = Notifier(
        ntfy_url=os.environ.get("NTFY_URL", "") or _dotenv_value("NTFY_URL", args.env_file),
        desktop=not args.no_desktop,
    )
    try:
        return run_watch(
            settings,
            interval_minutes=interval,
            once=args.once,
            notifier=notifier,
            state_path=state_path,
            course_ids=course_ids,
        )
    except KeyboardInterrupt:
        return 0
    finally:
        if lock is not None:
            lock.close()


def _dotenv_value(key: str, env_file: str | None) -> str:
    from pg_moodle_mcp.config import _load_dotenv

    return _load_dotenv(resolve_dotenv_path(Path(env_file) if env_file else None)).get(key, "")


def _startup_script_path() -> Path:
    import os

    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return (
        Path(appdata)
        / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        / "eNauczanie-straznik.vbs"
    )


def _cmd_watch_install(args: argparse.Namespace) -> int:
    import subprocess

    if sys.platform != "win32":
        print("Autostart przez folder Autostart działa tylko na Windows.")
        print("Na Linux/Raspberry Pi użyj systemd albo Dockera (patrz README).")
        return 1
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        pythonw = Path(sys.executable)
    env_file = resolve_dotenv_path(Path(args.env_file) if args.env_file else None).resolve()
    command = f'"{pythonw}" -m pg_moodle_mcp.cli watch --env-file "{env_file}"'
    vbs = (
        "' Uruchamia w tle strażnika eNauczania (pg-moodle-mcp watch).\r\n"
        "' Usuń ten plik albo wpisz: pg-moodle-mcp watch-uninstall\r\n"
        'CreateObject("WScript.Shell").Run "' + command.replace('"', '""') + '", 0, False\r\n'
    )
    from pg_moodle_mcp.watcher import stop_running_watcher

    if stop_running_watcher():
        print("Zatrzymano poprzednią kopię strażnika.")
        import time

        time.sleep(1)
    path = _startup_script_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(vbs, encoding="utf-16")
    print(f"Dodano do autostartu: {path}")
    subprocess.Popen(["wscript.exe", str(path)], close_fds=True)
    print("Strażnik uruchomiony w tle. Za chwilę pojawi się powiadomienie, że działa.")
    return 0


def _cmd_watch_stop(_args: argparse.Namespace) -> int:
    from pg_moodle_mcp.watcher import stop_running_watcher

    print("Zatrzymano strażnika." if stop_running_watcher() else "Strażnik nie działał.")
    return 0


def _cmd_watch_uninstall(args: argparse.Namespace) -> int:
    _cmd_watch_stop(args)
    path = _startup_script_path()
    if path.is_file():
        path.unlink()
        print(f"Usunięto z autostartu: {path}")
    else:
        print("Strażnik nie był w autostarcie.")
    return 0


def _cmd_gen_key(_args: argparse.Namespace) -> int:
    print(secrets.token_urlsafe(32))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pg-moodle-mcp",
        description="Read-only MCP server for eNauczanie PG (enauczanie.pg.edu.pl)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="Get a Moodle token via Moja PG SSO and save it to .env")
    p_login.add_argument("--moodle-url", help=f"Moodle base URL (default: {DEFAULT_MOODLE_URL})")
    p_login.add_argument("--env-file", help="Path to .env file to update (default: project .env)")
    p_login.add_argument("--open", action="store_true", help="Open the SSO launch URL in your browser")
    p_login.add_argument("--token-input", help="Non-interactive moodlemobile://token=... or wstoken")
    p_login.add_argument(
        "--strict-passport",
        action="store_true",
        help="Require the token to come from the launch URL printed in this session",
    )
    p_login.add_argument("--no-save", action="store_true", help="Only verify, do not write .env")
    p_login.set_defaults(func=_cmd_login)

    p_doctor = sub.add_parser("doctor", help="Verify Moodle token and check supported read-only functions")
    p_doctor.add_argument("--env-file", help="Path to .env file (default: ./.env or project .env)")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_serve = sub.add_parser("serve", help="Run the read-only MCP server (Streamable HTTP or stdio)")
    p_serve.add_argument(
        "--transport",
        choices=["http", "stdio"],
        default="http",
        help="MCP transport: 'http' (Streamable HTTP, default) or 'stdio'",
    )
    p_serve.add_argument("--env-file", help="Path to .env file (default: ./.env or project .env)")
    p_serve.add_argument("--host", help="Bind host for HTTP mode (default: MCP_HOST or 127.0.0.1)")
    p_serve.add_argument("--port", type=int, help="Bind port for HTTP mode (default: MCP_PORT or 8000)")
    p_serve.add_argument("--path", help="MCP HTTP endpoint path (default: /mcp)")
    p_serve.add_argument(
        "--stateless",
        action="store_true",
        help="Run Streamable HTTP in stateless mode (useful behind simple proxies/restarts)",
    )
    p_serve.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Allow binding HTTP on LAN without MCP_API_KEY (not recommended)",
    )
    p_serve.add_argument("--log-level", default="info", help="Uvicorn/server log level")
    p_serve.set_defaults(func=_cmd_serve)

    p_cc = sub.add_parser(
        "claude-config", help="Print the Claude Desktop config entry for this installation"
    )
    p_cc.add_argument("--env-file", help="Path to .env file (default: project .env)")
    p_cc.set_defaults(func=_cmd_claude_config)

    p_watch = sub.add_parser("watch", help="Watch eNauczanie for new files/grades/posts and notify")
    p_watch.add_argument("--env-file", help="Path to .env file (default: project .env)")
    p_watch.add_argument("--interval", type=float, help="Minutes between checks (default 15)")
    p_watch.add_argument("--once", action="store_true", help="Check once, print changes and exit")
    p_watch.add_argument("--courses", help="Only watch these course ids (comma-separated)")
    p_watch.add_argument("--no-desktop", action="store_true", help="No desktop notifications")
    p_watch.add_argument("--test-notify", action="store_true", help="Send one test notification and exit")
    p_watch.set_defaults(func=_cmd_watch)

    p_wi = sub.add_parser("watch-install", help="Start the watcher now and at every Windows login")
    p_wi.add_argument("--env-file", help="Path to .env file (default: project .env)")
    p_wi.set_defaults(func=_cmd_watch_install)

    p_ws = sub.add_parser("watch-stop", help="Stop the watcher running in the background")
    p_ws.set_defaults(func=_cmd_watch_stop)

    p_wu = sub.add_parser("watch-uninstall", help="Stop the watcher and remove it from autostart")
    p_wu.set_defaults(func=_cmd_watch_uninstall)

    p_gen = sub.add_parser("gen-key", help="Generate a random MCP_API_KEY Bearer secret")
    p_gen.set_defaults(func=_cmd_gen_key)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
