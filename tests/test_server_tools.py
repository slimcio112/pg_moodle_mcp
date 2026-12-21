"""Tests for MCP tool registrations, annotations, and get_whats_new aggregation."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import respx

from pg_moodle_mcp.config import Settings
from pg_moodle_mcp.moodle import MoodleClient
from pg_moodle_mcp.server import build_mcp_server
from pg_moodle_mcp.state import StateStore


def _extract_result_dict(tool_result: Any) -> dict[str, Any]:
    if hasattr(tool_result, "structured_content") and isinstance(tool_result.structured_content, dict):
        return tool_result.structured_content
    if isinstance(tool_result, tuple) and len(tool_result) == 2 and isinstance(tool_result[1], dict):
        return tool_result[1]
    blocks = getattr(tool_result, "content", tool_result)
    for block in blocks:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"Could not extract JSON payload from tool result: {tool_result!r}")


async def test_all_registered_tools_have_readonly_annotations(tmp_path: Path) -> None:
    settings = Settings(moodle_token="test-token-1234567890", state_file=tmp_path / "state.json")
    mcp = build_mcp_server(settings)
    tools = await mcp.list_tools()
    assert len(tools) >= 15
    for tool in tools:
        assert tool.annotations is not None, f"Tool {tool.name} missing annotations"
        assert tool.annotations.read_only_hint is True, f"Tool {tool.name} not marked read_only_hint"
        assert tool.annotations.destructive_hint is False, f"Tool {tool.name} destructive_hint not False"


async def test_get_whats_new_aggregates_and_tolerates_partial_errors(tmp_path: Path) -> None:
    now = int(time.time())
    recent_ts = now - 3600
    old_ts = now - 20 * 86400

    def _moodle_dispatch(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        fn = form["wsfunction"][0]

        if fn == "core_webservice_get_site_info":
            return httpx.Response(
                200,
                json={
                    "sitename": "eNauczanie PG",
                    "siteurl": "https://enauczanie.pg.edu.pl/2025",
                    "userid": 7,
                    "username": "jk123456",
                    "fullname": "Jan Kowalski",
                    "release": "4.5",
                    "functions": [{"name": "core_webservice_get_site_info"}],
                },
            )
        if fn == "core_course_get_enrolled_courses_by_timeline_classification":
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {"id": 101, "shortname": "ASD", "fullname": "Algorytmy i struktury danych"}
                    ]
                },
            )
        if fn == "message_popup_get_popup_notifications":
            return httpx.Response(
                200,
                json={
                    "unreadcount": 1,
                    "notifications": [
                        {
                            "id": 900,
                            "subject": "Nowa ocena z zadania 1",
                            "read": False,
                            "timecreated": recent_ts,
                            "smallmessage": "<p>Otrzymałeś <b>10/10</b></p>",
                            "contexturl": "https://enauczanie.pg.edu.pl/2025/mod/assign/view.php?id=5",
                        }
                    ],
                },
            )
        if fn == "core_calendar_get_action_events_by_timesort":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "id": 55,
                            "name": "Zadanie domowe 2 - termin",
                            "timestart": now + 2 * 86400,
                            "modulename": "assign",
                            "course": {"id": 101, "fullname": "Algorytmy i struktury danych"},
                        }
                    ]
                },
            )
        if fn == "mod_assign_get_assignments":
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {
                            "id": 101,
                            "fullname": "Algorytmy i struktury danych",
                            "assignments": [
                                {
                                    "id": 12,
                                    "name": "Zadanie 2",
                                    "duedate": now + 2 * 86400,
                                    "timemodified": recent_ts,
                                    "intro": "<p>Treść zadania</p>",
                                }
                            ],
                        }
                    ]
                },
            )
        if fn == "mod_forum_get_forums_by_courses":
            return httpx.Response(
                200,
                json=[{"id": 301, "course": 101, "name": "Ogłoszenia", "type": "news"}],
            )
        if fn == "mod_forum_get_forum_discussions":
            return httpx.Response(
                200,
                json={
                    "discussions": [
                        {
                            "discussion": 401,
                            "name": "Kolokwium - sala",
                            "userfullname": "Prof. Nowak",
                            "numreplies": 2,
                            "timemodified": recent_ts,
                            "message": "<p>Sala <b>3180</b></p>",
                        },
                        {
                            "discussion": 402,
                            "name": "Stare ogłoszenie",
                            "userfullname": "Prof. Nowak",
                            "numreplies": 0,
                            "timemodified": old_ts,
                            "message": "<p>Dawno temu</p>",
                        },
                    ]
                },
            )
        if fn == "core_course_get_updates_since":
            # Simulate a restricted endpoint to verify graceful warning handling
            return httpx.Response(
                200,
                json={
                    "exception": "webservice_access_exception",
                    "errorcode": "accessexception",
                    "message": "Disabled on this site",
                },
            )
        if fn == "gradereport_user_get_grade_items":
            return httpx.Response(
                200,
                json={
                    "usergrades": [
                        {
                            "courseid": 101,
                            "gradeitems": [
                                {
                                    "id": 801,
                                    "itemname": "Zadanie 1",
                                    "gradeformatted": "10,00",
                                    "percentageformatted": "100,00 %",
                                    "feedback": "<p>Świetnie!</p>",
                                    "gradedategraded": recent_ts,
                                },
                                {
                                    "id": 802,
                                    "itemname": "Zadanie 0",
                                    "gradeformatted": "8,00",
                                    "gradedategraded": old_ts,
                                },
                            ],
                        }
                    ]
                },
            )
        raise AssertionError(f"Unexpected wsfunction in test: {fn}")

    with respx.mock() as mock:
        mock.post("https://enauczanie.pg.edu.pl/2025/webservice/rest/server.php").mock(
            side_effect=_moodle_dispatch
        )
        state_store = StateStore(tmp_path / "state.json")
        settings = Settings(moodle_token="test-token-1234567890", state_file=tmp_path / "state.json")
        async with MoodleClient(
            base_url=settings.moodle_url,
            token=settings.moodle_token,
            cache_ttl=0,
        ) as client:
            mcp = build_mcp_server(settings, client=client, state_store=state_store)
            raw = await mcp.call_tool("get_whats_new", {"days": 7, "save_checkpoint": True})
            data = _extract_result_dict(raw)

    assert data["courses_checked"] == 1
    assert len(data["new_grades"]) == 1
    assert data["new_grades"][0]["item_name"] == "Zadanie 1"
    assert data["new_grades"][0]["feedback"] == "Świetnie!"

    assert len(data["new_forum_discussions"]) == 1
    assert data["new_forum_discussions"][0]["subject"] == "Kolokwium - sala"
    assert "3180" in data["new_forum_discussions"][0]["preview"]

    assert len(data["assignments"]) == 1
    assert len(data["upcoming_deadlines"]) == 1
    assert len(data["notifications"]) == 1
    assert any("course_updates[101]" in w for w in data["warnings"])
    assert data["checkpoint_saved_at"] is not None
    assert state_store.get_last_checked() is not None
