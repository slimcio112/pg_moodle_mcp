"""Background watcher: polls eNauczanie PG and notifies about anything new.

Read-only, like the rest of the project: it only uses allowlisted Moodle functions,
remembers what it has already seen in a small local JSON file, and shows a desktop
notification (Windows toast) or sends a push (ntfy) when something new appears.
No LLM is involved.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from pg_moodle_mcp.config import Settings
from pg_moodle_mcp.html_utils import format_timestamp
from pg_moodle_mcp.moodle import MoodleAuthError, MoodleClient, MoodleError

logger = logging.getLogger("pg_moodle_mcp.watch")

APP_ID = "eNauczaniePG.Watcher"
APP_DISPLAY_NAME = "eNauczanie PG"
LOCK_PORT = 47815  # localhost port used as a single-instance lock
MAX_SEPARATE_TOASTS = 4

_MLANG_PL = re.compile(r"\{mlang pl\}(.*?)\{mlang\}", re.DOTALL)
_MLANG_ANY = re.compile(r"\{mlang [a-z_]+\}(.*?)\{mlang\}", re.DOTALL)


def clean_name(text: str | None) -> str:
    """Turn Moodle multilang strings like '{mlang pl}Statystyka{mlang}{mlang en}...' into 'Statystyka'."""
    if not text:
        return ""
    m = _MLANG_PL.search(text)
    if m:
        return m.group(1).strip()
    m = _MLANG_ANY.search(text)
    if m:
        return m.group(1).strip()
    return text.strip()


@dataclass(frozen=True)
class Change:
    kind: str  # file | module | grade | forum | assignment | deadline | notification
    course: str
    title: str
    url: str | None = None

    @property
    def headline(self) -> str:
        labels = {
            "file": "Nowy plik",
            "module": "Nowy materiał",
            "grade": "Nowa ocena",
            "forum": "Nowy wpis na forum",
            "assignment": "Nowe zadanie",
            "deadline": "Zmiana terminu",
            "notification": "Powiadomienie",
        }
        return labels.get(self.kind, "Nowość")


# --------------------------------------------------------------------------- snapshot


async def take_snapshot(
    client: MoodleClient, course_ids: list[int] | None = None
) -> tuple[dict[str, Any], dict[int, str]]:
    """Collect a flat {key: fingerprint-dict} view of everything worth watching."""
    courses = await client.get_active_courses("inprogress")
    if course_ids:
        wanted = set(course_ids)
        courses = [c for c in courses if c.get("id") in wanted]
    names = {
        int(c["id"]): clean_name(c.get("fullname") or c.get("shortname"))
        for c in courses
        if isinstance(c.get("id"), int)
    }
    ids = list(names)
    userid = await client.get_userid()
    snap: dict[str, Any] = {}

    async def contents(cid: int) -> None:
        res = await client.call("core_course_get_contents", {"courseid": cid}, bypass_cache=True)
        for sec in res if isinstance(res, list) else []:
            for mod in sec.get("modules") or []:
                cmid = mod.get("id")
                if mod.get("modname") in {"subsection", "label"} or cmid is None:
                    continue
                snap[f"mod:{cmid}"] = {
                    "course": cid,
                    "name": mod.get("name"),
                    "url": mod.get("url"),
                }
                for f in mod.get("contents") or []:
                    if f.get("type") != "file":
                        continue
                    fname = f.get("filename") or ""
                    if fname == "index.html":  # page body, changes on every edit
                        continue
                    snap[f"file:{cmid}:{f.get('filepath', '/')}{fname}"] = {
                        "course": cid,
                        "name": fname,
                        "module": mod.get("name"),
                        "ts": f.get("timemodified") or 0,
                        "url": mod.get("url"),
                    }

    async def grades(cid: int) -> None:
        try:
            res = await client.call(
                "gradereport_user_get_grade_items",
                {"courseid": cid, "userid": userid},
                bypass_cache=True,
            )
        except MoodleAuthError:
            raise
        except MoodleError as exc:
            # e.g. nopermissiontoviewgrades: the course simply has no visible gradebook
            logger.debug("grades for course %s skipped: %s", cid, exc)
            return
        for ug in (res.get("usergrades") or []) if isinstance(res, dict) else []:
            for item in ug.get("gradeitems") or []:
                if item.get("itemtype") in {"course", "category"}:
                    continue
                shown = str(item.get("gradeformatted") or "").strip()
                if not item.get("gradedategraded") and shown in {"", "-", "–"}:
                    continue
                snap[f"grade:{cid}:{item.get('id')}"] = {
                    "course": cid,
                    "name": item.get("itemname") or "ocena",
                    "value": re.sub(r"<[^>]+>", "", shown).replace("&nbsp;", " "),
                    "ts": item.get("gradedategraded") or 0,
                    "url": f"{client.base_url}/grade/report/user/index.php?id={cid}",
                }

    async def forums() -> None:
        if not ids:
            return
        res = await client.call(
            "mod_forum_get_forums_by_courses", {"courseids": ids}, bypass_cache=True
        )

        async def discussions(forum: dict[str, Any]) -> None:
            fid = forum.get("id")
            if not isinstance(fid, int):
                return
            try:
                d = await client.call(
                    "mod_forum_get_forum_discussions",
                    {"forumid": fid, "sortorder": 1, "perpage": 10, "page": 0},
                    bypass_cache=True,
                )
            except MoodleError as exc:
                logger.debug("forum %s skipped: %s", fid, exc)
                return
            for disc in (d.get("discussions") or []) if isinstance(d, dict) else []:
                did = disc.get("discussion")
                snap[f"forum:{did}"] = {
                    "course": forum.get("course"),
                    "name": disc.get("name") or disc.get("subject"),
                    "forum": forum.get("name"),
                    "ts": disc.get("timemodified") or 0,
                    "url": f"{client.base_url}/mod/forum/discuss.php?d={did}",
                }

        await asyncio.gather(*(discussions(f) for f in (res if isinstance(res, list) else [])))

    async def assignments() -> None:
        if not ids:
            return
        res = await client.call("mod_assign_get_assignments", {"courseids": ids}, bypass_cache=True)
        for course in (res.get("courses") or []) if isinstance(res, dict) else []:
            for a in course.get("assignments") or []:
                snap[f"assign:{a.get('id')}"] = {
                    "course": course.get("id"),
                    "name": a.get("name"),
                    "due": a.get("duedate") or 0,
                    "url": f"{client.base_url}/mod/assign/view.php?id={a.get('cmid')}",
                }

    async def notifications() -> None:
        res = await client.call(
            "message_popup_get_popup_notifications",
            {"useridto": userid, "newestfirst": 1, "limit": 20, "offset": 0},
            bypass_cache=True,
        )
        for n in (res.get("notifications") or []) if isinstance(res, dict) else []:
            snap[f"notif:{n.get('id')}"] = {
                "course": None,
                "name": n.get("subject"),
                "ts": n.get("timecreated") or 0,
                "url": n.get("contexturl"),
            }

    jobs = [contents(c) for c in ids] + [grades(c) for c in ids]
    jobs += [forums(), assignments(), notifications()]
    results = await asyncio.gather(*jobs, return_exceptions=True)
    for res in results:
        if isinstance(res, MoodleAuthError):
            raise res
        if isinstance(res, Exception):
            logger.warning("part of the check failed: %s", res)
    return snap, names


def diff_snapshots(
    old: dict[str, Any], new: dict[str, Any], names: dict[int, str]
) -> list[Change]:
    """Return what is new or changed in `new` compared with `old`."""
    changes: list[Change] = []
    new_modules = {k for k in new if k.startswith("mod:") and k not in old}

    def course_name(entry: dict[str, Any]) -> str:
        cid = entry.get("course")
        return names.get(cid, "") if isinstance(cid, int) else ""

    for key, entry in new.items():
        prev = old.get(key)
        kind = key.split(":", 1)[0]
        cname = course_name(entry)
        url = entry.get("url")

        if kind == "file":
            cmid = key.split(":")[1]
            if prev is None:
                # A brand-new resource with a file: report the file, not the module twice.
                new_modules.discard(f"mod:{cmid}")
                changes.append(Change("file", cname, entry["name"], url))
            elif entry.get("ts", 0) > prev.get("ts", 0):
                changes.append(Change("file", cname, f"{entry['name']} (zaktualizowany)", url))
        elif kind == "grade":
            if prev is None or entry.get("value") != prev.get("value"):
                value = f": {entry['value']}" if entry.get("value") else ""
                changes.append(Change("grade", cname, f"{entry['name']}{value}", url))
        elif kind == "forum":
            if prev is None:
                changes.append(Change("forum", cname, entry["name"], url))
            elif entry.get("ts", 0) > prev.get("ts", 0):
                changes.append(Change("forum", cname, f"{entry['name']} (nowa odpowiedź)", url))
        elif kind == "assign":
            if prev is None:
                due = format_timestamp(entry.get("due")) if entry.get("due") else None
                extra = f" (termin {due[:16].replace('T', ' ')})" if due else ""
                changes.append(Change("assignment", cname, f"{entry['name']}{extra}", url))
            elif entry.get("due") != prev.get("due") and entry.get("due"):
                due = (format_timestamp(entry["due"]) or "")[:16].replace("T", " ")
                changes.append(Change("deadline", cname, f"{entry['name']}: nowy termin {due}", url))
        elif kind == "notif" and prev is None:
            changes.append(Change("notification", cname, entry.get("name") or "", url))

    for key in sorted(new_modules):
        entry = new[key]
        changes.append(Change("module", course_name(entry), entry.get("name") or "", entry.get("url")))

    # Moodle notifications usually duplicate forum posts / grades already reported.
    if any(c.kind != "notification" for c in changes):
        changes = [c for c in changes if c.kind != "notification"]
    return changes


# --------------------------------------------------------------------------- notifying


class Notifier:
    def __init__(self, *, ntfy_url: str = "", desktop: bool = True) -> None:
        self.ntfy_url = ntfy_url.strip()
        self.desktop = desktop

    def send(self, title: str, message: str, url: str | None = None) -> None:
        logger.info("NOTIFY %s | %s | %s", title, message.replace("\n", " / "), url or "")
        if self.desktop:
            self._desktop(title, message, url)
        if self.ntfy_url:
            self._ntfy(title, message, url)

    _registered = False

    @classmethod
    def _register_app_id(cls) -> None:
        """Register our AppUserModelID in HKCU so Windows actually displays the toasts.

        Toasts from an unregistered app id are silently dropped on recent Windows builds.
        Only touches HKCU\\Software\\Classes\\AppUserModelId\\<APP_ID> (no admin rights).
        """
        if cls._registered:
            return
        try:
            import winreg

            key = winreg.CreateKey(
                winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_ID}"
            )
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_DISPLAY_NAME)
            winreg.CloseKey(key)
        except OSError as exc:
            logger.warning("could not register notification app id: %s", exc)
        cls._registered = True

    def _desktop(self, title: str, message: str, url: str | None) -> None:
        if sys.platform != "win32":
            return
        self._register_app_id()
        try:
            from winotify import Notification, audio

            toast = Notification(app_id=APP_ID, title=title, msg=message, launch=url or "")
            toast.set_audio(audio.Default, loop=False)
            if url:
                toast.add_actions(label="Otwórz", launch=url)
            toast.show()
        except Exception as exc:  # noqa: BLE001 - a failed toast must never stop the watcher
            logger.warning("desktop notification failed: %s", exc)

    def _ntfy(self, title: str, message: str, url: str | None) -> None:
        headers = {"Title": title.encode("utf-8"), "Tags": "mortar_board"}
        if url:
            headers["Click"] = url.encode("utf-8")
        try:
            httpx.post(self.ntfy_url, content=message.encode("utf-8"), headers=headers, timeout=15)
        except httpx.HTTPError as exc:
            logger.warning("ntfy notification failed: %s", exc)

    def announce(self, changes: list[Change]) -> None:
        if not changes:
            return
        if len(changes) <= MAX_SEPARATE_TOASTS:
            for c in changes:
                title = f"{c.headline}" + (f" – {c.course}" if c.course else "")
                self.send(title, c.title, c.url)
            return
        lines = [f"• {c.headline}: {c.title}" + (f" ({c.course})" if c.course else "") for c in changes]
        shown = lines[:6] + ([f"… i {len(lines) - 6} więcej"] if len(lines) > 6 else [])
        self.send(f"eNauczanie: {len(changes)} nowości", "\n".join(shown), changes[0].url)


# --------------------------------------------------------------------------- state & loop


def _load_state(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and "items" in data else None
    except (OSError, ValueError):
        return None


def _save_state(path: Path, items: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"saved_at": int(time.time()), "items": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    tmp.replace(path)


async def check_once(
    client: MoodleClient,
    state_path: Path,
    *,
    course_ids: list[int] | None = None,
) -> tuple[list[Change], bool]:
    """Run one check. Returns (changes, was_first_run)."""
    new, names = await take_snapshot(client, course_ids)
    state = _load_state(state_path)
    if state is None:
        _save_state(state_path, new)
        return [], True
    old = state["items"]
    changes = diff_snapshots(old, new, names)
    # Keep entries that a partial failure may have dropped this time, so they don't
    # come back as "new" on the next successful check.
    merged = {**old, **new}
    _save_state(state_path, merged)
    return changes, False


def acquire_single_instance_lock() -> socket.socket | None:
    """Bind a localhost port as a single-instance lock; also listens for a 'stop' request."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(1)
    except OSError:
        sock.close()
        return None

    def _serve() -> None:
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            with conn:
                try:
                    if conn.recv(16).strip() == b"stop":
                        logger.info("stop requested - exiting")
                        conn.sendall(b"ok")
                        os._exit(0)
                except OSError:
                    pass

    threading.Thread(target=_serve, daemon=True).start()
    return sock


def stop_running_watcher() -> bool:
    """Ask a running watcher (if any) to exit. Returns True if one was stopped."""
    try:
        with socket.create_connection(("127.0.0.1", LOCK_PORT), timeout=3) as conn:
            conn.sendall(b"stop")
            return conn.recv(8) == b"ok"
    except OSError:
        return False


def run_watch(
    settings: Settings,
    *,
    interval_minutes: float,
    once: bool,
    notifier: Notifier,
    state_path: Path,
    course_ids: list[int] | None = None,
) -> int:
    async def _main() -> int:
        auth_warned = False
        if not once:
            notifier.send(
                "Strażnik eNauczania działa",
                f"Sprawdzam co {interval_minutes:g} min. Dam znać o nowościach.",
            )
        async with MoodleClient(
            base_url=settings.moodle_url,
            token=settings.moodle_token,
            timeout=settings.request_timeout_seconds,
            cache_ttl=0,
            max_concurrency=min(3, settings.max_concurrency),
        ) as client:
            while True:
                try:
                    changes, first = await check_once(client, state_path, course_ids=course_ids)
                    auth_warned = False
                    if first:
                        logger.info("baseline saved to %s", state_path)
                        if once:
                            print("Pierwsze uruchomienie: zapisano stan początkowy (bez powiadomień).")
                    else:
                        logger.info("check done: %d change(s)", len(changes))
                        if once:
                            for c in changes:
                                print(f"[{c.headline}] {c.course}: {c.title}")
                            if not changes:
                                print("Brak nowości od ostatniego sprawdzenia.")
                        notifier.announce(changes)
                except MoodleAuthError as exc:
                    logger.error("auth error: %s", exc)
                    if not auth_warned:
                        notifier.send(
                            "eNauczanie: token nie działa",
                            "Uruchom ponownie: pg-moodle-mcp login",
                        )
                        auth_warned = True
                    if once:
                        return 1
                except (MoodleError, httpx.HTTPError, OSError) as exc:
                    logger.warning("check failed (will retry): %s", exc)
                    if once:
                        print(f"Sprawdzenie nieudane: {exc}", file=sys.stderr)
                        return 1
                if once:
                    return 0
                await asyncio.sleep(max(5.0, interval_minutes) * 60)

    return asyncio.run(_main())
