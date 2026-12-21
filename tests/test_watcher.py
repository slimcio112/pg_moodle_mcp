"""Tests for the background watcher (snapshot diffing and a full check against mocked Moodle)."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import respx

from pg_moodle_mcp.moodle import MoodleClient
from pg_moodle_mcp.watcher import Notifier, check_once, clean_name, diff_snapshots

BASE = "https://enauczanie.pg.edu.pl/2025"
NAMES = {7: "Analiza funkcjonalna I"}


def test_clean_name() -> None:
    assert clean_name("{mlang pl}Statystyka I{mlang}{mlang en}Statistics I{mlang}") == "Statystyka I"
    assert clean_name("Analiza funkcjonalna I") == "Analiza funkcjonalna I"


def test_diff_reports_new_file_not_also_new_module() -> None:
    old = {"mod:1": {"course": 7, "name": "Wykład 1"}}
    new = {
        **old,
        "mod:2": {"course": 7, "name": "KOL_I_wyniki", "url": "u"},
        "file:2:/wyniki.pdf": {"course": 7, "name": "wyniki.pdf", "ts": 5, "url": "u"},
    }
    changes = diff_snapshots(old, new, NAMES)
    assert [(c.kind, c.title) for c in changes] == [("file", "wyniki.pdf")]
    assert changes[0].course == "Analiza funkcjonalna I"


def test_diff_grades_forum_deadlines() -> None:
    old = {
        "grade:7:1": {"course": 7, "name": "K1", "value": "-"},
        "forum:9": {"course": 7, "name": "Ogłoszenie", "ts": 10},
        "assign:3": {"course": 7, "name": "Lab 5", "due": 100},
    }
    new = {
        "grade:7:1": {"course": 7, "name": "K1", "value": "9,00"},
        "forum:9": {"course": 7, "name": "Ogłoszenie", "ts": 20},
        "forum:10": {"course": 7, "name": "Termin poprawy", "ts": 30},
        "assign:3": {"course": 7, "name": "Lab 5", "due": 200},
        "notif:1": {"course": None, "name": "duplikat", "ts": 1},
    }
    kinds = sorted(c.kind for c in diff_snapshots(old, new, NAMES))
    assert kinds == ["deadline", "forum", "forum", "grade"]  # notification dropped as duplicate


def test_no_changes_means_no_notifications() -> None:
    snap = {"mod:1": {"course": 7, "name": "x"}}
    assert diff_snapshots(snap, dict(snap), NAMES) == []


def _router(contents: list) -> respx.MockRouter:
    def handler(request: httpx.Request) -> httpx.Response:
        fn = parse_qs(request.content.decode())["wsfunction"][0]
        data = {
            "core_course_get_enrolled_courses_by_timeline_classification": {
                "courses": [{"id": 7, "fullname": "Analiza funkcjonalna I"}]
            },
            "core_webservice_get_site_info": {"userid": 1},
            "core_course_get_contents": contents,
            "gradereport_user_get_grade_items": {"usergrades": []},
            "mod_forum_get_forums_by_courses": [],
            "mod_assign_get_assignments": {"courses": []},
            "message_popup_get_popup_notifications": {"notifications": []},
        }[fn]
        return httpx.Response(200, json=data)

    router = respx.mock(assert_all_called=False)
    router.post(f"{BASE}/webservice/rest/server.php").mock(side_effect=handler)
    return router


async def test_check_once_baseline_then_detects_new_file(tmp_path: Path) -> None:
    state = tmp_path / "watch_state.json"
    base_contents = [{"modules": [{"id": 1, "name": "Wykład 1", "modname": "resource", "contents": []}]}]
    with _router(base_contents):
        client = MoodleClient(base_url=BASE, token="t" * 32, cache_ttl=0)
        changes, first = await check_once(client, state)
        await client.aclose()
    assert first and changes == []
    assert "mod:1" in json.loads(state.read_text(encoding="utf-8"))["items"]

    new_contents = [
        {
            "modules": [
                {"id": 1, "name": "Wykład 1", "modname": "resource", "contents": []},
                {
                    "id": 2,
                    "name": "KOL_II_wyniki",
                    "modname": "resource",
                    "url": f"{BASE}/mod/resource/view.php?id=2",
                    "contents": [{"type": "file", "filename": "kol2.pdf", "timemodified": 99}],
                },
            ]
        }
    ]
    with _router(new_contents):
        client = MoodleClient(base_url=BASE, token="t" * 32, cache_ttl=0)
        changes, first = await check_once(client, state)
        await client.aclose()
    assert not first
    assert [(c.kind, c.course, c.title) for c in changes] == [
        ("file", "Analiza funkcjonalna I", "kol2.pdf")
    ]


def test_notifier_summarises_many_changes(monkeypatch) -> None:
    from pg_moodle_mcp.watcher import Change

    sent: list[tuple[str, str]] = []
    n = Notifier(desktop=False)
    monkeypatch.setattr(n, "send", lambda t, m, u=None: sent.append((t, m)))
    n.announce([Change("file", "AF", f"plik{i}.pdf") for i in range(8)])
    assert len(sent) == 1 and sent[0][0] == "eNauczanie: 8 nowości"
    assert "… i 2 więcej" in sent[0][1]
