"""MCP server exposing strictly read-only tools for eNauczanie PG (Moodle)."""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from pg_moodle_mcp import __version__
from pg_moodle_mcp.config import Settings
from pg_moodle_mcp.files import extract_text
from pg_moodle_mcp.html_utils import WARSAW_TZ, format_timestamp, html_to_text, parse_iso_timestamp
from pg_moodle_mcp.moodle import (
    READ_ONLY_FUNCTIONS,
    MoodleClient,
    MoodleError,
)
from pg_moodle_mcp.state import StateStore

logger = logging.getLogger(__name__)

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


class BearerAuthMiddleware:
    """ASGI middleware enforcing `Authorization: Bearer <MCP_API_KEY>` on HTTP endpoints."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        api_key: str,
        exempt_paths: frozenset[str] = frozenset({"/health"}),
    ) -> None:
        self.app = app
        self._api_key = api_key
        self._exempt_paths = exempt_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._api_key:
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in self._exempt_paths:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        auth_header = headers.get("authorization", "")
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip(), self._api_key):
            resp = JSONResponse(
                {"error": "unauthorized", "message": "Valid Bearer token required."},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _format_event(event: dict[str, Any]) -> dict[str, Any]:
    course = event.get("course") if isinstance(event.get("course"), dict) else {}
    return {
        "id": event.get("id"),
        "name": event.get("name"),
        "course_id": course.get("id") or event.get("courseid"),
        "course_name": course.get("fullname") or course.get("shortname"),
        "module": event.get("modulename"),
        "event_type": event.get("eventtype"),
        "start_time": format_timestamp(event.get("timestart")),
        "start_ts": event.get("timestart"),
        "overdue": event.get("overdue"),
        "description": html_to_text(event.get("description"), max_length=600),
        "url": event.get("url")
        or (event.get("action") or {}).get("url")
        if isinstance(event.get("action"), dict)
        else event.get("url"),
    }


def _format_course(course: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": course.get("id"),
        "shortname": course.get("shortname"),
        "fullname": course.get("fullname"),
        "category": course.get("coursecategory"),
        "start_date": format_timestamp(course.get("startdate")),
        "end_date": format_timestamp(course.get("enddate")),
        "progress": course.get("progress"),
        "completed": course.get("completed"),
        "url": course.get("viewurl"),
    }


def build_mcp_server(
    settings: Settings,
    *,
    client: MoodleClient | None = None,
    state_store: StateStore | None = None,
) -> MCPServer[Any]:
    """Create and configure the read-only eNauczanie PG MCPServer instance."""
    owns_client = client is None
    moodle = client or MoodleClient(
        base_url=settings.moodle_url,
        token=settings.moodle_token,
        timeout=settings.request_timeout_seconds,
        cache_ttl=settings.cache_ttl_seconds,
        max_concurrency=settings.max_concurrency,
    )
    state = state_store or StateStore(settings.state_file)

    @asynccontextmanager
    async def _lifespan(_server: MCPServer[Any]) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_client:
                await moodle.aclose()

    mcp = MCPServer(
        name="pg-moodle-mcp",
        title="eNauczanie PG (Read-Only)",
        description=(
            "Strictly read-only MCP server for eNauczanie PG (Gdańsk University of Technology "
            "Moodle) providing calendar events, deadlines, grades, assignments, quizzes, forums, "
            "course contents and files, notifications, and 'what's new' digests."
        ),
        instructions=(
            "All tools on this server are strictly read-only and never submit assignments, "
            "post messages, or mark notifications/forums as read. Use `get_whats_new` for a "
            "quick overview of recent updates, grades, forum activity, and upcoming deadlines."
        ),
        version=__version__,
        lifespan=_lifespan,
    )

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "service": "pg-moodle-mcp",
                "version": __version__,
                "moodle_url": settings.moodle_url,
                "read_only": True,
                "token_configured": bool(settings.moodle_token),
            }
        )

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="Get authenticated eNauczanie PG user info, site version, and available read-only API capabilities.",
    )
    async def get_account_info() -> dict[str, Any]:
        info = await moodle.get_site_info()
        enabled = {
            str(f["name"])
            for f in (info.get("functions") or [])
            if isinstance(f, dict) and "name" in f
        }
        supported = sorted(READ_ONLY_FUNCTIONS & enabled)
        missing = sorted(READ_ONLY_FUNCTIONS - enabled)
        return {
            "sitename": info.get("sitename"),
            "siteurl": info.get("siteurl"),
            "release": info.get("release"),
            "userid": info.get("userid"),
            "username": info.get("username"),
            "fullname": info.get("fullname"),
            "lang": info.get("lang"),
            "supported_readonly_functions_count": len(supported),
            "missing_readonly_functions": missing,
        }

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "List enrolled Moodle courses. classification: 'inprogress' (default), "
            "'future', 'past', 'all', 'favourites', or 'hidden'."
        ),
    )
    async def list_courses(classification: str = "inprogress") -> dict[str, Any]:
        courses = await moodle.get_active_courses(classification=classification)
        return {
            "classification": classification,
            "count": len(courses),
            "courses": [_format_course(c) for c in courses],
        }

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="Get upcoming calendar events from Moodle, optionally filtered to a single course_id.",
    )
    async def get_upcoming_events(course_id: int | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if course_id is not None:
            params["courseid"] = course_id
        res = await moodle.call("core_calendar_get_calendar_upcoming_view", params)
        events = res.get("events", []) if isinstance(res, dict) else []
        return {
            "course_id": course_id,
            "count": len(events),
            "events": [_format_event(e) for e in events],
        }

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Get actionable timeline deadlines (assignments, quizzes, etc.) sorted by due date. "
            "Includes overdue items by default."
        ),
    )
    async def get_action_events(
        days_ahead: int = 14,
        include_overdue: bool = True,
        limit: int = 30,
    ) -> dict[str, Any]:
        now = int(time.time())
        timesortfrom = now - (30 * 86400) if include_overdue else now
        timesortto = now + max(1, days_ahead) * 86400
        res = await moodle.call(
            "core_calendar_get_action_events_by_timesort",
            {
                "timesortfrom": timesortfrom,
                "timesortto": timesortto,
                "limitnum": max(1, min(limit, 50)),
            },
        )
        events = res.get("events", []) if isinstance(res, dict) else []
        return {
            "from": format_timestamp(timesortfrom),
            "to": format_timestamp(timesortto),
            "count": len(events),
            "events": [_format_event(e) for e in events],
        }

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="Get calendar events for a specific year and month (defaults to current Europe/Warsaw month).",
    )
    async def get_calendar_month(
        year: int | None = None,
        month: int | None = None,
        course_id: int | None = None,
    ) -> dict[str, Any]:
        now_dt = datetime.now(tz=WARSAW_TZ)
        target_year = year or now_dt.year
        target_month = month or now_dt.month
        params: dict[str, Any] = {"year": target_year, "month": target_month}
        if course_id is not None:
            params["courseid"] = course_id
        res = await moodle.call("core_calendar_get_calendar_monthly_view", params)
        events: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()
        for week in (res.get("weeks") or []) if isinstance(res, dict) else []:
            for day in week.get("days") or []:
                for ev in day.get("events") or []:
                    eid = ev.get("id")
                    if eid not in seen_ids:
                        seen_ids.add(eid)
                        events.append(_format_event(ev))
        return {
            "year": target_year,
            "month": target_month,
            "course_id": course_id,
            "count": len(events),
            "events": events,
        }

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "List assignments across enrolled courses (or specific course_ids) with due dates, "
            "descriptions, and attachment names."
        ),
    )
    async def list_assignments(
        course_ids: list[int] | None = None,
        include_past: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if course_ids:
            params["courseids"] = course_ids
        else:
            active = await moodle.get_active_courses("inprogress")
            if active:
                params["courseids"] = [c["id"] for c in active if "id" in c]

        res = await moodle.call("mod_assign_get_assignments", params)
        now = int(time.time())
        items: list[dict[str, Any]] = []
        for course in (res.get("courses") or []) if isinstance(res, dict) else []:
            cname = course.get("fullname") or course.get("shortname")
            cid = course.get("id")
            for assign in course.get("assignments") or []:
                duedate = assign.get("duedate") or 0
                if not include_past and duedate and duedate < now:
                    continue
                items.append(
                    {
                        "id": assign.get("id"),
                        "cmid": assign.get("cmid"),
                        "course_id": cid,
                        "course_name": cname,
                        "name": assign.get("name"),
                        "due_date": format_timestamp(duedate),
                        "due_ts": duedate,
                        "allow_submissions_from": format_timestamp(
                            assign.get("allowsubmissionsfromdate")
                        ),
                        "cutoff_date": format_timestamp(assign.get("cutoffdate")),
                        "modified_at": format_timestamp(assign.get("timemodified")),
                        "modified_ts": assign.get("timemodified"),
                        "intro": html_to_text(assign.get("intro"), max_length=1200),
                        "attachments": [
                            {"filename": f.get("filename"), "fileurl": f.get("fileurl")}
                            for f in (assign.get("introattachments") or [])
                        ],
                    }
                )
        items.sort(key=lambda x: (x["due_ts"] or 10**12, x["name"] or ""))
        return {"count": len(items), "assignments": items}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Get your read-only submission status, grade, and teacher feedback for a specific "
            "assignment_id (from list_assignments)."
        ),
    )
    async def get_assignment_status(assignment_id: int) -> dict[str, Any]:
        res = await moodle.call("mod_assign_get_submission_status", {"assignid": assignment_id})
        last_attempt = res.get("lastattempt") or {} if isinstance(res, dict) else {}
        submission = last_attempt.get("submission") or {}
        feedback = res.get("feedback") or {} if isinstance(res, dict) else {}
        grade_obj = feedback.get("grade") or {}

        feedback_comments: list[str] = []
        for plugin in feedback.get("plugins") or []:
            for field in plugin.get("editorfields") or []:
                cleaned = html_to_text(field.get("text"), max_length=2000)
                if cleaned:
                    feedback_comments.append(cleaned)

        return {
            "assignment_id": assignment_id,
            "submission_status": submission.get("status"),
            "grading_status": last_attempt.get("gradingstatus"),
            "submitted_at": format_timestamp(submission.get("timemodified")),
            "grade": feedback.get("gradefordisplay") or grade_obj.get("grade"),
            "graded_at": format_timestamp(feedback.get("gradeddate") or grade_obj.get("timemodified")),
            "feedback_comments": feedback_comments,
        }

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="List quizzes across active courses (or specific course_ids) with open/close times.",
    )
    async def list_quizzes(course_ids: list[int] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if course_ids:
            params["courseids"] = course_ids
        else:
            active = await moodle.get_active_courses("inprogress")
            if active:
                params["courseids"] = [c["id"] for c in active if "id" in c]

        res = await moodle.call("mod_quiz_get_quizzes_by_courses", params)
        quizzes = []
        for q in (res.get("quizzes") or []) if isinstance(res, dict) else []:
            quizzes.append(
                {
                    "id": q.get("id"),
                    "course_id": q.get("course"),
                    "course_module": q.get("coursemodule"),
                    "name": q.get("name"),
                    "time_open": format_timestamp(q.get("timeopen")),
                    "time_close": format_timestamp(q.get("timeclose")),
                    "time_limit_seconds": q.get("timelimit"),
                    "grade": q.get("grade"),
                    "intro": html_to_text(q.get("intro"), max_length=800),
                }
            )
        return {"count": len(quizzes), "quizzes": quizzes}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="Get overall course grades across all enrolled courses.",
    )
    async def get_course_grades() -> dict[str, Any]:
        userid = await moodle.get_userid()
        grades_res, courses = await asyncio.gather(
            moodle.call("gradereport_overview_get_course_grades", {"userid": userid}),
            moodle.get_active_courses("all"),
        )
        course_names = {
            c["id"]: c.get("fullname") or c.get("shortname")
            for c in courses
            if isinstance(c, dict) and "id" in c
        }
        rows = []
        for g in (grades_res.get("grades") or []) if isinstance(grades_res, dict) else []:
            cid = g.get("courseid")
            rows.append(
                {
                    "course_id": cid,
                    "course_name": course_names.get(cid),
                    "grade": g.get("grade"),
                    "raw_grade": g.get("rawgrade"),
                    "rank": g.get("rank"),
                }
            )
        return {"count": len(rows), "grades": rows}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Get detailed grade items, percentages, ranges, teacher feedback, and grading timestamps "
            "for a specific course_id."
        ),
    )
    async def get_grade_items(course_id: int, only_graded: bool = False) -> dict[str, Any]:
        userid = await moodle.get_userid()
        res = await moodle.call(
            "gradereport_user_get_grade_items",
            {"courseid": course_id, "userid": userid},
        )
        usergrades = (res.get("usergrades") or []) if isinstance(res, dict) else []
        items: list[dict[str, Any]] = []
        for ug in usergrades:
            for item in ug.get("gradeitems") or []:
                graded_ts = item.get("gradedategraded") or 0
                grade_formatted = item.get("gradeformatted")
                has_grade = bool(
                    graded_ts
                    or (
                        grade_formatted
                        and str(grade_formatted).strip() not in {"", "-", "–"}
                    )
                )
                if only_graded and not has_grade:
                    continue
                items.append(
                    {
                        "id": item.get("id"),
                        "item_name": item.get("itemname") or item.get("itemtype"),
                        "item_module": item.get("itemmodule"),
                        "grade": grade_formatted,
                        "grade_raw": item.get("graderaw"),
                        "grade_min": item.get("grademin"),
                        "grade_max": item.get("grademax"),
                        "percentage": item.get("percentageformatted"),
                        "feedback": html_to_text(item.get("feedback"), max_length=1000),
                        "graded_at": format_timestamp(graded_ts),
                        "graded_ts": graded_ts,
                        "submitted_at": format_timestamp(item.get("gradedatesubmitted")),
                    }
                )
        return {"course_id": course_id, "count": len(items), "grade_items": items}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="List forums (including course announcements / ogłoszenia) across active courses or given course_ids.",
    )
    async def list_forums(course_ids: list[int] | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if course_ids:
            params["courseids"] = course_ids
        else:
            active = await moodle.get_active_courses("inprogress")
            if active:
                params["courseids"] = [c["id"] for c in active if "id" in c]

        res = await moodle.call("mod_forum_get_forums_by_courses", params)
        forums = []
        for f in res if isinstance(res, list) else []:
            forums.append(
                {
                    "id": f.get("id"),
                    "cmid": f.get("cmid"),
                    "course_id": f.get("course"),
                    "name": f.get("name"),
                    "type": f.get("type"),
                    "num_discussions": f.get("numdiscussions"),
                    "intro": html_to_text(f.get("intro"), max_length=400),
                }
            )
        return {"count": len(forums), "forums": forums}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="List recent discussions in a forum_id (from list_forums), sorted by latest activity.",
    )
    async def list_forum_discussions(forum_id: int, limit: int = 20) -> dict[str, Any]:
        res = await moodle.call(
            "mod_forum_get_forum_discussions",
            {"forumid": forum_id, "sortorder": 1, "perpage": max(1, min(limit, 50)), "page": 0},
        )
        discussions = []
        for d in (res.get("discussions") or []) if isinstance(res, dict) else []:
            discussions.append(
                {
                    "discussion_id": d.get("discussion"),
                    "name": d.get("name") or d.get("subject"),
                    "author": d.get("userfullname"),
                    "pinned": d.get("pinned"),
                    "num_replies": d.get("numreplies"),
                    "created_at": format_timestamp(d.get("created")),
                    "modified_at": format_timestamp(d.get("timemodified")),
                    "modified_ts": d.get("timemodified"),
                    "preview": html_to_text(d.get("message"), max_length=500),
                }
            )
        return {"forum_id": forum_id, "count": len(discussions), "discussions": discussions}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="Read all posts in a forum discussion_id (from list_forum_discussions).",
    )
    async def get_discussion_posts(discussion_id: int, limit: int = 50) -> dict[str, Any]:
        res = await moodle.call(
            "mod_forum_get_discussion_posts",
            {"discussionid": discussion_id, "sortby": "created", "sortdirection": "ASC"},
        )
        posts = []
        for p in ((res.get("posts") or []) if isinstance(res, dict) else [])[: max(1, min(limit, 100))]:
            author = p.get("author") if isinstance(p.get("author"), dict) else {}
            attachments = [
                {"filename": a.get("filename"), "url": a.get("url")}
                for a in (p.get("attachments") or [])
                if isinstance(a, dict)
            ]
            posts.append(
                {
                    "id": p.get("id"),
                    "parent_id": p.get("parentid"),
                    "subject": p.get("subject"),
                    "author": author.get("fullname") or p.get("userfullname"),
                    "created_at": format_timestamp(p.get("timecreated")),
                    "message": html_to_text(p.get("message"), max_length=4000),
                    "attachments": attachments,
                }
            )
        return {"discussion_id": discussion_id, "count": len(posts), "posts": posts}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="List sections and modules (files, pages, assignments, forums, links) in a course_id.",
    )
    async def get_course_contents(
        course_id: int,
        include_descriptions: bool = False,
    ) -> dict[str, Any]:
        res = await moodle.call("core_course_get_contents", {"courseid": course_id})
        sections = []
        for sec in res if isinstance(res, list) else []:
            modules = []
            for mod in sec.get("modules") or []:
                mod_item: dict[str, Any] = {
                    "id": mod.get("id"),
                    "instance": mod.get("instance"),
                    "name": mod.get("name"),
                    "modname": mod.get("modname"),
                    "url": mod.get("url"),
                }
                if include_descriptions and mod.get("description"):
                    mod_item["description"] = html_to_text(mod.get("description"), max_length=600)
                contents = mod.get("contents") or []
                if contents:
                    mod_item["files"] = [
                        {
                            "filename": c.get("filename"),
                            "type": c.get("type"),
                            "mimetype": c.get("mimetype"),
                            "filesize": c.get("filesize"),
                            "fileurl": c.get("fileurl"),
                            "modified_at": format_timestamp(c.get("timemodified")),
                        }
                        for c in contents[:20]
                    ]
                modules.append(mod_item)
            sections.append(
                {
                    "id": sec.get("id"),
                    "name": sec.get("name"),
                    "summary": html_to_text(sec.get("summary"), max_length=400)
                    if include_descriptions
                    else "",
                    "modules": modules,
                }
            )
        return {"course_id": course_id, "section_count": len(sections), "sections": sections}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Read the text of a course file (PDF, TXT, HTML, Markdown, LaTeX source, code...) "
            "from eNauczanie PG. Pass a `fileurl` returned by get_course_contents, "
            "list_assignments (attachments) or get_discussion_posts (attachments). "
            "Use `page_from`/`page_to` (1-based) to read part of a long PDF."
        ),
    )
    async def read_course_file(
        file_url: str,
        page_from: int | None = None,
        page_to: int | None = None,
        max_chars: int = 30000,
    ) -> dict[str, Any]:
        content, ctype = await moodle.download_file(file_url)
        filename = file_url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        result = extract_text(
            content,
            content_type=ctype,
            filename=filename,
            page_from=page_from,
            page_to=page_to,
            max_chars=max(1000, min(max_chars, 200000)),
        )
        return {"file_url": file_url.split("?", 1)[0], "filename": filename, **result}

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description="Get Moodle bell notifications (read-only; never marks notifications as read).",
    )
    async def get_notifications(limit: int = 20, unread_only: bool = False) -> dict[str, Any]:
        userid = await moodle.get_userid()
        res = await moodle.call(
            "message_popup_get_popup_notifications",
            {"useridto": userid, "newestfirst": 1, "limit": max(1, min(limit, 50)), "offset": 0},
        )
        items = []
        for n in (res.get("notifications") or []) if isinstance(res, dict) else []:
            if unread_only and n.get("read"):
                continue
            items.append(
                {
                    "id": n.get("id"),
                    "subject": n.get("subject"),
                    "component": n.get("component"),
                    "event_type": n.get("eventtype"),
                    "read": bool(n.get("read")),
                    "created_at": format_timestamp(n.get("timecreated")),
                    "created_ts": n.get("timecreated"),
                    "text": html_to_text(
                        n.get("smallmessage") or n.get("fullmessagehtml") or n.get("fullmessage"),
                        max_length=800,
                    ),
                    "url": n.get("contexturl"),
                }
            )
        return {
            "unread_count": res.get("unreadcount") if isinstance(res, dict) else None,
            "count": len(items),
            "notifications": items,
        }

    @mcp.tool(
        annotations=READ_ONLY_ANNOTATIONS,
        description=(
            "Digest of everything new on eNauczanie PG since a given time: unread/recent notifications, "
            "new or updated grades, new forum discussions/announcements, updated course modules, "
            "new/updated assignments, and upcoming deadlines. "
            "Pass `since` (ISO-8601), `days` (default 7), or `use_last_checked=True`."
        ),
    )
    async def get_whats_new(
        since: str | None = None,
        days: int = 7,
        upcoming_days: int = 14,
        use_last_checked: bool = False,
        save_checkpoint: bool = False,
        course_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        if since:
            since_ts = parse_iso_timestamp(since)
        elif use_last_checked:
            last_ts = state.get_last_checked()
            since_ts = last_ts if last_ts is not None else now - max(1, days) * 86400
        else:
            since_ts = now - max(1, days) * 86400

        userid = await moodle.get_userid()
        active_courses = await moodle.get_active_courses("inprogress")
        if course_ids:
            target_courses = [c for c in active_courses if c.get("id") in set(course_ids)]
            target_ids = list(course_ids)
        else:
            target_courses = active_courses
            target_ids = [c["id"] for c in target_courses if isinstance(c.get("id"), int)]

        course_name_map = {
            c["id"]: c.get("fullname") or c.get("shortname")
            for c in target_courses
            if isinstance(c, dict) and isinstance(c.get("id"), int)
        }
        warnings: list[str] = []

        async def _fetch_notifications() -> list[dict[str, Any]]:
            try:
                res = await moodle.call(
                    "message_popup_get_popup_notifications",
                    {"useridto": userid, "newestfirst": 1, "limit": 30, "offset": 0},
                )
                out = []
                for n in (res.get("notifications") or []) if isinstance(res, dict) else []:
                    created = n.get("timecreated") or 0
                    if created >= since_ts or not n.get("read"):
                        out.append(
                            {
                                "id": n.get("id"),
                                "subject": n.get("subject"),
                                "read": bool(n.get("read")),
                                "created_at": format_timestamp(created),
                                "text": html_to_text(
                                    n.get("smallmessage") or n.get("fullmessage"),
                                    max_length=400,
                                ),
                                "url": n.get("contexturl"),
                            }
                        )
                return out
            except MoodleError as exc:
                warnings.append(f"notifications: {exc}")
                return []

        async def _fetch_upcoming() -> list[dict[str, Any]]:
            try:
                res = await moodle.call(
                    "core_calendar_get_action_events_by_timesort",
                    {
                        "timesortfrom": now - 7 * 86400,
                        "timesortto": now + max(1, upcoming_days) * 86400,
                        "limitnum": 30,
                    },
                )
                return [_format_event(e) for e in (res.get("events") or []) if isinstance(e, dict)]
            except MoodleError as exc:
                warnings.append(f"upcoming_deadlines: {exc}")
                return []

        async def _fetch_course_updates(cid: int) -> list[dict[str, Any]]:
            try:
                res = await moodle.call(
                    "core_course_get_updates_since",
                    {"courseid": cid, "since": since_ts},
                )
                instances = (res.get("instances") or []) if isinstance(res, dict) else []
                if not instances:
                    return []
                return [
                    {
                        "course_id": cid,
                        "course_name": course_name_map.get(cid),
                        "context_level": inst.get("contextlevel"),
                        "module_id": inst.get("id"),
                        "updates": [
                            u.get("name") for u in (inst.get("updates") or []) if isinstance(u, dict)
                        ],
                    }
                    for inst in instances
                ]
            except MoodleError as exc:
                warnings.append(f"course_updates[{cid}]: {exc}")
                return []

        async def _fetch_recent_grades(cid: int) -> list[dict[str, Any]]:
            try:
                res = await moodle.call(
                    "gradereport_user_get_grade_items",
                    {"courseid": cid, "userid": userid},
                )
                out = []
                for ug in (res.get("usergrades") or []) if isinstance(res, dict) else []:
                    for item in ug.get("gradeitems") or []:
                        graded_ts = item.get("gradedategraded") or 0
                        if graded_ts >= since_ts:
                            out.append(
                                {
                                    "course_id": cid,
                                    "course_name": course_name_map.get(cid),
                                    "item_name": item.get("itemname") or item.get("itemtype"),
                                    "grade": item.get("gradeformatted"),
                                    "percentage": item.get("percentageformatted"),
                                    "feedback": html_to_text(item.get("feedback"), max_length=400),
                                    "graded_at": format_timestamp(graded_ts),
                                }
                            )
                return out
            except MoodleError as exc:
                warnings.append(f"grades[{cid}]: {exc}")
                return []

        async def _fetch_recent_assignments() -> list[dict[str, Any]]:
            if not target_ids:
                return []
            try:
                res = await moodle.call("mod_assign_get_assignments", {"courseids": target_ids})
                out = []
                for course in (res.get("courses") or []) if isinstance(res, dict) else []:
                    cid = course.get("id")
                    cname = course.get("fullname") or course_name_map.get(cid)
                    for a in course.get("assignments") or []:
                        mod_ts = a.get("timemodified") or 0
                        due_ts = a.get("duedate") or 0
                        if mod_ts >= since_ts or (now <= due_ts <= now + upcoming_days * 86400):
                            out.append(
                                {
                                    "id": a.get("id"),
                                    "course_id": cid,
                                    "course_name": cname,
                                    "name": a.get("name"),
                                    "due_date": format_timestamp(due_ts),
                                    "modified_at": format_timestamp(mod_ts),
                                    "is_recently_updated": mod_ts >= since_ts,
                                }
                            )
                return out
            except MoodleError as exc:
                warnings.append(f"assignments: {exc}")
                return []

        async def _fetch_recent_forum_posts() -> list[dict[str, Any]]:
            if not target_ids:
                return []
            try:
                forums = await moodle.call(
                    "mod_forum_get_forums_by_courses", {"courseids": target_ids}
                )
            except MoodleError as exc:
                warnings.append(f"forums: {exc}")
                return []

            async def _forum_recent(forum: dict[str, Any]) -> list[dict[str, Any]]:
                fid = forum.get("id")
                if not isinstance(fid, int):
                    return []
                try:
                    dres = await moodle.call(
                        "mod_forum_get_forum_discussions",
                        {"forumid": fid, "sortorder": 1, "perpage": 10, "page": 0},
                    )
                except MoodleError as exc:
                    warnings.append(f"forum_discussions[{fid}]: {exc}")
                    return []

                recent = []
                for d in (dres.get("discussions") or []) if isinstance(dres, dict) else []:
                    mod_ts = d.get("timemodified") or 0
                    if mod_ts >= since_ts:
                        recent.append(
                            {
                                "course_id": forum.get("course"),
                                "course_name": course_name_map.get(forum.get("course")),
                                "forum_id": fid,
                                "forum_name": forum.get("name"),
                                "discussion_id": d.get("discussion"),
                                "subject": d.get("name") or d.get("subject"),
                                "author": d.get("userfullname"),
                                "num_replies": d.get("numreplies"),
                                "modified_at": format_timestamp(mod_ts),
                                "modified_ts": mod_ts,
                                "preview": html_to_text(d.get("message"), max_length=350),
                            }
                        )
                return recent

            forum_lists = await asyncio.gather(
                *(_forum_recent(f) for f in (forums if isinstance(forums, list) else []))
            )
            flattened = [item for sublist in forum_lists for item in sublist]
            flattened.sort(key=lambda x: x.get("modified_ts") or 0, reverse=True)
            return flattened

        (
            notifications,
            upcoming_deadlines,
            assignments,
            forum_posts,
            *per_course_results,
        ) = await asyncio.gather(
            _fetch_notifications(),
            _fetch_upcoming(),
            _fetch_recent_assignments(),
            _fetch_recent_forum_posts(),
            *(_fetch_course_updates(cid) for cid in target_ids),
            *(_fetch_recent_grades(cid) for cid in target_ids),
        )

        n_courses = len(target_ids)
        course_updates = [
            item for sublist in per_course_results[:n_courses] for item in sublist
        ]
        new_grades = [
            item for sublist in per_course_results[n_courses:] for item in sublist
        ]

        checkpoint_saved_at = None
        if save_checkpoint:
            checkpoint_saved_at = format_timestamp(state.set_last_checked(now))

        return {
            "since": format_timestamp(since_ts),
            "checked_at": format_timestamp(now),
            "checkpoint_saved_at": checkpoint_saved_at,
            "courses_checked": len(target_ids),
            "new_grades": new_grades,
            "new_forum_discussions": forum_posts,
            "assignments": assignments,
            "upcoming_deadlines": upcoming_deadlines,
            "course_module_updates": course_updates,
            "notifications": notifications,
            "warnings": warnings,
        }

    return mcp


def build_transport_security(settings: Settings) -> TransportSecuritySettings:
    """Configure DNS-rebinding & Origin checks suitable for localhost, LAN, or HTTPS tunnels."""
    loopback_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    loopback_origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]

    if "*" in settings.allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            validate_host=False,
            validate_origin=True,
            allowed_hosts=loopback_hosts,
            allowed_origins=[*loopback_origins, *settings.allowed_origins],
        )

    if settings.allowed_hosts:
        expanded_hosts: list[str] = [*loopback_hosts]
        for entry in settings.allowed_hosts:
            expanded_hosts.append(entry)
            if ":" not in entry:
                expanded_hosts.append(f"{entry}:*")
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            validate_host=True,
            validate_origin=True,
            allowed_hosts=expanded_hosts,
            allowed_origins=[*loopback_origins, *settings.allowed_origins],
        )

    is_loopback = settings.host in {"127.0.0.1", "localhost", "::1"}
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        # When bound to 0.0.0.0 or a LAN IP without an explicit MCP_ALLOWED_HOSTS list,
        # allow LAN Host headers while keeping Origin validation active against browser CSRF.
        validate_host=is_loopback,
        validate_origin=True,
        allowed_hosts=loopback_hosts,
        allowed_origins=[*loopback_origins, *settings.allowed_origins],
    )


def build_http_app(
    settings: Settings,
    *,
    client: MoodleClient | None = None,
    state_store: StateStore | None = None,
    stateless_http: bool = False,
) -> ASGIApp:
    """Build the Streamable HTTP ASGI app wrapped with optional Bearer token auth."""
    mcp = build_mcp_server(settings, client=client, state_store=state_store)
    starlette_app = mcp.streamable_http_app(
        streamable_http_path=settings.mcp_path,
        stateless_http=stateless_http,
        transport_security=build_transport_security(settings),
        host=settings.host,
    )
    if settings.mcp_api_key:
        return BearerAuthMiddleware(starlette_app, api_key=settings.mcp_api_key)
    return starlette_app
