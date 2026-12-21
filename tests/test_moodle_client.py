"""Tests for strictly read-only MoodleClient."""

from __future__ import annotations

import httpx
import pytest
import respx

from pg_moodle_mcp.moodle import (
    READ_ONLY_FUNCTIONS,
    MoodleAccessError,
    MoodleAuthError,
    MoodleClient,
    MoodleError,
    ReadOnlyViolationError,
    flatten_moodle_params,
)


def test_flatten_moodle_params() -> None:
    flat = flatten_moodle_params(
        {
            "courseids": [10, 20],
            "flag": True,
            "options": [{"name": "excludecontents", "value": False}],
            "skip": None,
        }
    )
    assert flat == [
        ("courseids[0]", "10"),
        ("courseids[1]", "20"),
        ("flag", "1"),
        ("options[0][name]", "excludecontents"),
        ("options[0][value]", "0"),
    ]


@pytest.mark.parametrize(
    "blocked_fn",
    [
        "mod_forum_add_discussion",
        "mod_forum_add_discussion_post",
        "mod_assign_save_submission",
        "mod_assign_submit_for_grading",
        "core_message_send_instant_messages",
        "core_calendar_create_calendar_events",
        "core_course_view_course",
        "message_popup_mark_all_notifications_as_read",
        "core_completion_update_activity_completion_status_manually",
    ],
)
async def test_blocks_non_readonly_functions_before_network(blocked_fn: str) -> None:
    assert blocked_fn not in READ_ONLY_FUNCTIONS
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post("https://enauczanie.pg.edu.pl/2025/webservice/rest/server.php")
        async with MoodleClient(
            base_url="https://enauczanie.pg.edu.pl/2025",
            token="secret-token-value-123456",
        ) as client:
            with pytest.raises(ReadOnlyViolationError):
                await client.call(blocked_fn, {"id": 1})
        assert not route.called


async def test_caches_read_only_calls_and_respects_bypass() -> None:
    with respx.mock() as mock:
        route = mock.post("https://enauczanie.pg.edu.pl/2025/webservice/rest/server.php").mock(
            return_value=httpx.Response(200, json={"userid": 42, "sitename": "eNauczanie PG"})
        )
        async with MoodleClient(
            base_url="https://enauczanie.pg.edu.pl/2025",
            token="secret-token-value-123456",
            cache_ttl=60.0,
        ) as client:
            first = await client.call("core_webservice_get_site_info")
            second = await client.call("core_webservice_get_site_info")
            third = await client.call("core_webservice_get_site_info", bypass_cache=True)

        assert first == second == third
        assert route.call_count == 2


async def test_maps_moodle_auth_and_access_errors_and_redacts_token() -> None:
    secret = "super-secret-token-999999"
    with respx.mock() as mock:
        mock.post("https://enauczanie.pg.edu.pl/2025/webservice/rest/server.php").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "exception": "moodle_exception",
                        "errorcode": "invalidtoken",
                        "message": f"Invalid token {secret}",
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "exception": "webservice_access_exception",
                        "errorcode": "accessexception",
                        "message": "Access control exception",
                    },
                ),
                httpx.Response(500, text=f"Server error {secret}"),
            ]
        )
        async with MoodleClient(
            base_url="https://enauczanie.pg.edu.pl/2025",
            token=secret,
            cache_ttl=0,
        ) as client:
            with pytest.raises(MoodleAuthError) as auth_exc:
                await client.call("core_webservice_get_site_info")
            assert secret not in str(auth_exc.value)
            assert "[REDACTED]" in str(auth_exc.value)

            with pytest.raises(MoodleAccessError):
                await client.call("core_course_get_contents", {"courseid": 1})

            with pytest.raises(MoodleError) as http_exc:
                await client.call("core_webservice_get_site_info")
            assert secret not in str(http_exc.value)
