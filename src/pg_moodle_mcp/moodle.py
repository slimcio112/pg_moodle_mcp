"""Strictly read-only Moodle REST Web Services client."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Self
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

# Hardcoded allowlist of strictly read-only Moodle Web Service functions.
# Deliberately excludes all write, delete, submission, messaging, and even
# state-mutating read-receipt/view functions (*_view_*, *_mark_*, *_log_*).
READ_ONLY_FUNCTIONS: frozenset[str] = frozenset(
    {
        # Site & user info
        "core_webservice_get_site_info",
        # Courses & content
        "core_enrol_get_users_courses",
        "core_course_get_enrolled_courses_by_timeline_classification",
        "core_course_get_contents",
        "core_course_get_updates_since",
        # Calendar & timeline deadlines
        "core_calendar_get_calendar_upcoming_view",
        "core_calendar_get_calendar_monthly_view",
        "core_calendar_get_calendar_day_view",
        "core_calendar_get_action_events_by_timesort",
        "core_calendar_get_action_events_by_course",
        # Assignments & quizzes
        "mod_assign_get_assignments",
        "mod_assign_get_submission_status",
        "mod_quiz_get_quizzes_by_courses",
        # Grades
        "gradereport_overview_get_course_grades",
        "gradereport_user_get_grade_items",
        # Forums & announcements
        "mod_forum_get_forums_by_courses",
        "mod_forum_get_forum_discussions",
        "mod_forum_get_discussion_posts",
        # Notifications & direct messages (read-only)
        "message_popup_get_popup_notifications",
        "core_message_get_conversations",
        "core_message_get_conversation_messages",
        # Course resources
        "mod_page_get_pages_by_courses",
        "mod_resource_get_resources_by_courses",
        "mod_folder_get_folders_by_courses",
    }
)


class MoodleError(RuntimeError):
    """Base error for Moodle API interactions."""


class ReadOnlyViolationError(MoodleError):
    """Raised if code ever attempts to call a non-allowlisted Moodle function."""


class MoodleAuthError(MoodleError):
    """Raised when the Moodle token is missing, invalid, or expired."""


class MoodleAccessError(MoodleError):
    """Raised when Moodle denies access to a specific function or resource."""


def flatten_moodle_params(params: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Encode nested dicts/lists into Moodle's PHP form-style query parameters."""
    if not params:
        return []
    out: list[tuple[str, str]] = []

    def _walk(prefix: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, bool):
            out.append((prefix, "1" if value else "0"))
        elif isinstance(value, (int, float, str)):
            out.append((prefix, str(value)))
        elif isinstance(value, (list, tuple)):
            for idx, item in enumerate(value):
                _walk(f"{prefix}[{idx}]", item)
        elif isinstance(value, dict):
            for key, item in value.items():
                _walk(f"{prefix}[{key}]", item)
        else:
            out.append((prefix, str(value)))

    for key, value in params.items():
        _walk(str(key), value)
    return out


MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024


class MoodleClient:
    """Async read-only client for Moodle's /webservice/rest/server.php endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        timeout: float = 25.0,
        cache_ttl: float = 45.0,
        max_concurrency: int = 5,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token.strip()
        self.timeout = timeout
        self.cache_ttl = max(0.0, cache_ttl)
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency))
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            headers={"User-Agent": "pg-moodle-mcp/0.1 (read-only)"},
            follow_redirects=True,
        )
        self._cache: dict[str, tuple[float, Any]] = {}
        self._site_info: dict[str, Any] | None = None

    @property
    def rest_endpoint(self) -> str:
        return f"{self.base_url}/webservice/rest/server.php"

    def _redact(self, text: str) -> str:
        if self._token and self._token in text:
            return text.replace(self._token, "[REDACTED]")
        return text

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def clear_cache(self) -> None:
        self._cache.clear()
        self._site_info = None

    async def call(
        self,
        wsfunction: str,
        params: dict[str, Any] | None = None,
        *,
        bypass_cache: bool = False,
    ) -> Any:
        """Invoke an allowlisted read-only Moodle Web Service function."""
        if wsfunction not in READ_ONLY_FUNCTIONS:
            raise ReadOnlyViolationError(
                f"Blocked non-read-only Moodle function '{wsfunction}'. "
                "This MCP server strictly allows read-only queries."
            )

        if not self._token:
            raise MoodleAuthError(
                "MOODLE_TOKEN is not configured. Run `pg-moodle-mcp login` to authenticate."
            )

        cache_key = ""
        if self.cache_ttl > 0 and not bypass_cache:
            cache_key = f"{wsfunction}:{json.dumps(params or {}, sort_keys=True, default=str)}"
            cached = self._cache.get(cache_key)
            if cached is not None:
                expires_at, payload = cached
                if time.monotonic() < expires_at:
                    return payload
                self._cache.pop(cache_key, None)

        form_fields: list[tuple[str, str]] = [
            ("wstoken", self._token),
            ("wsfunction", wsfunction),
            ("moodlewsrestformat", "json"),
        ]
        form_fields.extend(flatten_moodle_params(params))

        encoded_body = urlencode(form_fields).encode("utf-8")

        try:
            async with self._semaphore:
                resp = await self._client.post(
                    self.rest_endpoint,
                    content=encoded_body,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise MoodleError(
                self._redact(f"HTTP error calling Moodle '{wsfunction}': {exc}")
            ) from None

        try:
            data = resp.json()
        except ValueError as exc:
            raise MoodleError(
                self._redact(f"Invalid JSON from Moodle '{wsfunction}': {exc}")
            ) from None

        if isinstance(data, dict) and ("exception" in data or "errorcode" in data):
            code = str(data.get("errorcode") or "unknown")
            message = self._redact(str(data.get("message") or data.get("error") or "Moodle error"))
            if code in {"invalidtoken", "expiredtoken", "missingparam"}:
                raise MoodleAuthError(
                    f"Moodle authentication failed ({code}): {message}. "
                    "Re-run `pg-moodle-mcp login` to refresh your token."
                )
            if code in {"accessexception", "nopermissions", "servicenotavailable"}:
                raise MoodleAccessError(
                    f"Moodle denied access to '{wsfunction}' ({code}): {message}"
                )
            raise MoodleError(f"Moodle error in '{wsfunction}' ({code}): {message}")

        if self.cache_ttl > 0 and cache_key:
            self._cache[cache_key] = (time.monotonic() + self.cache_ttl, data)

        return data

    def _to_webservice_file_url(self, file_url: str) -> str:
        """Validate that a file URL points at this Moodle's pluginfile endpoint.

        The token is appended to the request, so refusing any other host or path keeps it
        from ever being sent anywhere except this Moodle instance.
        """
        base = urlsplit(self.base_url)
        target = urlsplit(file_url.strip())
        if target.scheme != base.scheme or target.netloc.lower() != base.netloc.lower():
            raise MoodleAccessError("Only files hosted on this eNauczanie instance can be read.")
        base_path = base.path.rstrip("/")
        path = target.path
        if path.startswith(f"{base_path}/pluginfile.php/"):
            path = f"{base_path}/webservice/pluginfile.php/" + path[len(f"{base_path}/pluginfile.php/"):]
        if not path.startswith(f"{base_path}/webservice/pluginfile.php/"):
            raise MoodleAccessError("Only Moodle file URLs (pluginfile.php) can be read.")
        return urlunsplit((target.scheme, target.netloc, path, "", ""))

    async def download_file(
        self, file_url: str, *, max_bytes: int = MAX_DOWNLOAD_BYTES
    ) -> tuple[bytes, str]:
        """Download a course file (read-only). Returns (content, content_type)."""
        if not self._token:
            raise MoodleAuthError("MOODLE_TOKEN is not configured. Run `pg-moodle-mcp login`.")
        url = self._to_webservice_file_url(file_url)
        try:
            async with self._semaphore, self._client.stream(
                "GET",
                url,
                params={"token": self._token},
                follow_redirects=False,
            ) as resp:
                if resp.status_code != 200:
                    raise MoodleError(f"Could not download file (HTTP {resp.status_code}).")
                ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise MoodleError(
                            f"File is larger than {max_bytes // (1024 * 1024)} MB; not downloaded."
                        )
                    chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise MoodleError(self._redact(f"HTTP error downloading file: {exc}")) from None
        content = b"".join(chunks)
        if ctype == "application/json" and content.lstrip().startswith(b"{"):
            try:
                data = json.loads(content)
            except ValueError:
                data = None
            if isinstance(data, dict) and ("error" in data or "errorcode" in data):
                raise MoodleAccessError(
                    self._redact(f"Moodle refused the file: {data.get('error') or data.get('errorcode')}")
                )
        return content, ctype

    async def get_site_info(self, *, bypass_cache: bool = False) -> dict[str, Any]:
        if self._site_info is not None and not bypass_cache:
            return self._site_info
        info = await self.call("core_webservice_get_site_info", bypass_cache=bypass_cache)
        if not isinstance(info, dict):
            raise MoodleError("Unexpected response from core_webservice_get_site_info")
        self._site_info = info
        return info

    async def get_userid(self) -> int:
        info = await self.get_site_info()
        userid = info.get("userid")
        if not isinstance(userid, int):
            raise MoodleError("Could not determine Moodle userid from site info")
        return userid

    async def get_enabled_functions(self) -> set[str]:
        info = await self.get_site_info()
        funcs = info.get("functions") or []
        return {str(f["name"]) for f in funcs if isinstance(f, dict) and "name" in f}

    async def get_active_courses(
        self,
        classification: str = "inprogress",
    ) -> list[dict[str, Any]]:
        """Return enrolled courses, falling back to core_enrol_get_users_courses if needed."""
        allowed = {"inprogress", "future", "past", "all", "favourites", "hidden"}
        if classification not in allowed:
            classification = "inprogress"

        try:
            res = await self.call(
                "core_course_get_enrolled_courses_by_timeline_classification",
                {"classification": classification, "limit": 0, "offset": 0},
            )
            if isinstance(res, dict) and isinstance(res.get("courses"), list):
                return res["courses"]
        except MoodleAccessError:
            pass

        userid = await self.get_userid()
        res = await self.call("core_enrol_get_users_courses", {"userid": userid})
        return res if isinstance(res, list) else []
