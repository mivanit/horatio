"""Phone notifications through ntfy (https://ntfy.sh): alarms this server raises
and clears, and other dashboards that stop answering.

The settings live in notify.json beside config.json, not in config.json: that
file is served to every visitor, and an ntfy topic name is a password (anyone
who knows it can read the topic). ``python/server.py --setup-notify`` writes it;
docs/notifications.md describes it. Without the file nothing is sent.

Sending never holds up the alarm tracker: a pass hands its events over and
moves on, and a message that cannot be delivered is logged and dropped. There
is no retry queue, so a notification lost while ntfy is down stays lost; the
dashboard and logs/events.jsonl still have the alarm.

May import: core.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple
from urllib.parse import urlsplit

import httpx

from horatio import core, drive_presence

NOTIFY_FILE: Final[Path] = core.ROOT_DIR / "notify.json"
PUBLIC_SERVER: Final[str] = "https://ntfy.sh"
# What ntfy accepts as a topic name; anything else is refused or, with a "/",
# silently posted to a different topic.
TOPIC: Final[re.Pattern[str]] = re.compile(r"[-_A-Za-z0-9]{1,64}")
# Watched dashboards are asked for /api/version this often; this many misses in
# a row (the third comes about two minutes after the first) is "not responding",
# so one slow answer pages nobody.
WATCH_INTERVAL: Final[float] = 60.0
WATCH_MISSES: Final[int] = 3
WATCH_TIMEOUT: Final[float] = 10.0
SEND_TIMEOUT: Final[float] = 15.0
# Messages waiting to be sent: at most one per alarm-tracker pass (30 s), plugin
# run or service-check round that changed something, plus watched-dashboard
# outages and recoveries. Sends time out after SEND_TIMEOUT, so this fills only
# while ntfy is slow or unreachable for a long time; later messages are dropped.
QUEUE_LIMIT: Final[int] = 100
# ntfy turns a message over 4096 bytes into an attachment, which a server without
# an attachment cache refuses; longer bodies are cut to this many bytes.
BODY_LIMIT: Final[int] = 3500
HOST: Final[str] = socket.gethostname()


class Watch(NamedTuple):
    name: str
    url: str


class Settings(NamedTuple):
    url: str  # the topic's full URL: server address, then /topic
    token: str | None
    watch: tuple[Watch, ...]
    # An alarm sent loud within this many hours is sent silently when it comes
    # back; 0 sends every return loud.
    repeat_quiet_hours: float = 24.0


class Message(NamedTuple):
    title: str
    body: str
    priority: int  # ntfy's 1 (min) to 5 (max); 3 is the default


class AlarmBatch(NamedTuple):
    events: tuple[dict[str, Any], ...]


def _http_url(value: Any) -> bool:
    """An http(s) URL with a host that httpx can use: a typo such as a port with
    a letter in it must stop setup and startup, not every later send."""
    if not isinstance(value, str):
        return False
    try:
        url: httpx.URL = httpx.URL(value)
    except httpx.InvalidURL:
        return False
    return url.scheme in ("http", "https") and bool(url.host)


def parse_settings(raw: Any) -> Settings:
    """notify.json's content as Settings; ValueError says what is wrong."""
    if not isinstance(raw, dict):
        raise ValueError("must be a JSON object")
    url: Any = raw.get("url")
    parts = urlsplit(url) if _http_url(url) else None
    if (
        parts is None
        or parts.query
        or parts.fragment
        or not TOPIC.fullmatch(parts.path.rstrip("/").rpartition("/")[2])
    ):
        raise ValueError(
            '"url" must be the topic URL, e.g. https://ntfy.sh/<topic>; a topic is'
            " 1-64 letters, digits, - or _"
        )
    token: Any = raw.get("token")
    # It goes into an HTTP header, which takes printable ASCII only.
    if token is not None and not (
        isinstance(token, str) and token.isascii() and token.isprintable()
    ):
        raise ValueError('"token" must be a string of printable ASCII, or null')
    watch: Any = raw.get("watch", [])
    if not isinstance(watch, list) or not all(
        isinstance(w, dict) and _http_url(w.get("url")) for w in watch
    ):
        raise ValueError(
            '"watch" must be a list of {"name": "<label>", "url": "http://host:8080"}'
        )
    quiet: Any = raw.get("repeat_quiet_hours", 24)
    if isinstance(quiet, bool) or not isinstance(quiet, (int, float)) or quiet < 0:
        raise ValueError('"repeat_quiet_hours" must be a number of hours, 0 or more')
    return Settings(
        url=url.rstrip("/"),
        token=token or None,
        watch=tuple(
            Watch(str(w.get("name") or urlsplit(w["url"]).hostname), w["url"])
            for w in watch
        ),
        repeat_quiet_hours=float(quiet),
    )


def load_settings(path: Path | None = None) -> Settings | None:
    """notify.json's settings, or None without the file. ValueError names the
    file and the problem when it exists but cannot be used."""
    path = path or NOTIFY_FILE
    try:
        return parse_settings(json.loads(path.read_text()))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error


# ---------------------------------------------------------------------------
# What to say
# ---------------------------------------------------------------------------


def duration(seconds: float) -> str:
    """A short human duration: 45 s, 37 min, 2 h 5 min, 3 d 4 h."""
    s: int = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} d {s % 86400 // 3600} h"


class Repeats:
    """When each alarm was last sent loud, so one that keeps coming back (a unit
    failing every few hours, a plugin card flipping) buzzes once per window and
    is sent silently in between. In memory only: a restart forgets it."""

    def __init__(self, window_hours: float) -> None:
        self.window: float = window_hours * 3600
        self.loud: dict[tuple[str, str], tuple[float, int]] = {}

    @staticmethod
    def identity(event: dict[str, Any]) -> tuple[str, str] | None:
        key = event.get("key")
        return (
            (str(event.get("source", "")), key)
            if isinstance(key, str) and key
            else None
        )

    def quiet(self, event: dict[str, Any], now: float) -> bool:
        """Quiet only after successful publication at this severity or higher."""
        key = self.identity(event)
        last = self.loud.get(key) if key is not None else None
        priority = 3 if event.get("severity") == "warning" else 4
        return (
            last is not None
            and 0 <= now - last[0] < self.window
            and priority <= last[1]
        )

    def sent(self, events: Sequence[dict[str, Any]], at: float) -> None:
        """Remember normal-priority events only after the sender succeeds.

        Use the same decision time as message construction. If the batch was
        truncated, leave every event eligible rather than silence omitted alarms.
        """
        lines = [(event, _event_line(event, self, at)) for event in events]
        body = "\n".join(line[0] for _, line in lines if line is not None)
        if len(body.encode()) > BODY_LIMIT:
            return
        for event, line in lines:
            key = self.identity(event)
            if key is not None and line is not None and line[1] >= 3:
                self.loud[key] = (at, line[1])


def _event_line(
    event: dict[str, Any], repeats: Repeats | None = None, now: float = 0.0
) -> tuple[str, int] | None:
    """One alarm event as a line and its priority, or None for events nobody
    needs on a phone (boots, gaps, value changes, operator actions). An alarm
    raised when the tracker first sees a source is ``initial``: it was already
    there, and a fresh install must not page for everything already wrong.

    A latched alarm whose fault returns is always loud. A new alarm, or new log
    entries on a reviewed one, is silent (priority 2, "again") when ``repeats``
    says it was sent loud recently. A review that lapses only because its evidence
    cannot be read now is not news at all."""
    kind: Any = event.get("event")
    text: str = str(event.get("text") or event.get("key") or "unnamed alarm")
    warning: bool = event.get("severity") == "warning"
    reason: Any = event.get("reason")
    if kind == "reopened" and reason == "evidence_unavailable":
        return None
    # Startup plugin faults may be new since the last run. Prefer an extra alert
    # to silence, without new persistent bookkeeping. Broken collection is also
    # actionable on startup; its initial observation must not suppress the alert.
    notify_initial = event.get("source") == "plugin_cards" or (
        event.get("source") == "dashboard"
        and (
            event.get("key") in ("filesystem/checks", "hwmon/read")
            or str(event.get("key")).startswith("collector/")
            or drive_presence.missing_key(str(event.get("key")))
        )
    )
    if (
        kind == "raised" and (not event.get("initial") or notify_initial)
    ) or kind == "reopened":
        returned: bool = kind == "reopened" and reason == "fault_returned"
        if not returned and repeats is not None and repeats.quiet(event, now):
            return f"{'Warning' if warning else 'Alarm'} again: {text}", 2
        return (f"Warning: {text}", 3) if warning else (f"Alarm: {text}", 4)
    if kind == "changed" and event.get("reason") == "severity":
        return (
            (f"Now a warning: {text}", 2) if warning else (f"Now an alarm: {text}", 4)
        )
    if kind == "cleared":
        took: Any = event.get("active_for_s")
        after: str = f" (after {duration(took)})" if isinstance(took, int) else ""
        return f"Cleared{after}: {text}", 2
    return None


def alarm_message(
    host: str,
    events: Sequence[dict[str, Any]],
    repeats: Repeats | None = None,
    now: float = 0.0,
) -> Message | None:
    """One message for one tracker pass, or None when nothing in it matters."""
    lines: list[tuple[str, int]] = [
        line
        for line in (_event_line(event, repeats, now) for event in events)
        if line is not None
    ]
    if not lines:
        return None
    title: str = host if len(lines) == 1 else f"{host}: {len(lines)} alarm changes"
    return Message(
        title,
        _fit([text for text, _ in lines]),
        max(priority for _, priority in lines),
    )


def _fit(lines: list[str]) -> str:
    """The lines joined, cut to BODY_LIMIT bytes at a line with a count of the
    rest (a single line longer than that is cut too)."""
    body: str = "\n".join(lines)
    if len(body.encode()) <= BODY_LIMIT:
        return body
    kept: list[str] = []
    for i, line in enumerate(lines):
        more: str = f"+{len(lines) - i} more on the dashboard"
        if len("\n".join([*kept, line, more]).encode()) > BODY_LIMIT:
            if not kept:
                cut: bytes = line.encode()[: BODY_LIMIT - len(more) - 2]
                kept.append(cut.decode(errors="ignore"))
                more = (
                    f"+{len(lines) - 1} more on the dashboard" if len(lines) > 1 else ""
                )
            return "\n".join([*kept, more] if more else kept)
        kept.append(line)
    return "\n".join(kept)


class PeerState:
    """Whether one watched dashboard answers, and what to say when that changes."""

    def __init__(self, watch: Watch) -> None:
        self.watch: Watch = watch
        self.misses: int = 0
        self.failing_since: float | None = None

    def observe(self, ok: bool, now: float) -> Message | None:
        name: str = self.watch.name
        if ok:
            message: Message | None = None
            if self.misses >= WATCH_MISSES and self.failing_since is not None:
                message = Message(
                    HOST,
                    f"{name} is back after {duration(now - self.failing_since)}",
                    2,
                )
            self.misses, self.failing_since = 0, None
            return message
        if self.misses == 0:
            self.failing_since = now
        self.misses += 1
        if self.misses == WATCH_MISSES and self.failing_since is not None:
            since: str = time.strftime("%H:%M", time.localtime(self.failing_since))
            return Message(
                HOST, f"{name} not responding since {since} ({self.watch.url})", 4
            )
        return None


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

_TAGS: Final[dict[int, str]] = {
    5: "rotating_light",
    4: "rotating_light",
    3: "bell",
    2: "white_check_mark",
    1: "white_check_mark",
}


def _publish_request(settings: Settings, message: Message) -> dict[str, Any]:
    """Keyword arguments for httpx's post. ntfy's JSON form (the server's root,
    with the topic in the body), so titles need no header encoding."""
    server, _, topic = settings.url.rpartition("/")
    return {
        "url": server,
        "json": {
            "topic": topic,
            "title": message.title,
            "message": message.body,
            "priority": message.priority,
            "tags": [_TAGS[message.priority]],
        },
        "headers": (
            {"Authorization": f"Bearer {settings.token}"} if settings.token else {}
        ),
        "timeout": SEND_TIMEOUT,
    }


_queue: asyncio.Queue[Message | AlarmBatch] | None = None
_repeats: Repeats | None = None


def alarm_events(events: Sequence[dict[str, Any]]) -> None:
    """Hand newly observed alarm transitions to the sender. Never blocks."""
    if _queue is None:
        return
    batch = tuple(dict(event) for event in events if _event_line(event) is not None)
    if batch:
        _put(AlarmBatch(batch))


def warn(text: str) -> None:
    """Send one high-priority line about Horatio itself. Never blocks."""
    _put(Message(HOST, text, 4))


def _put(message: Message | AlarmBatch) -> None:
    if _queue is None:
        return
    try:
        _queue.put_nowait(message)
    except asyncio.QueueFull:
        core.logger.warning("ntfy: queue full, dropped %r", message)


async def _send(
    client: httpx.AsyncClient, settings: Settings, message: Message
) -> bool:
    error: Exception
    try:
        response: httpx.Response = await client.post(
            **_publish_request(settings, message)
        )
        response.raise_for_status()
        return True
    except httpx.HTTPError as error:
        core.logger.warning("ntfy: could not send %r: %s", message.body, error)
    except Exception:
        # Anything else (a URL or header httpx refuses) costs this message only.
        core.logger.exception("ntfy: could not send %r", message.body)
    return False


async def _sender(client: httpx.AsyncClient, settings: Settings) -> None:
    assert _queue is not None
    while True:
        pending = await _queue.get()
        if isinstance(pending, Message):
            await _send(client, settings, pending)
            continue
        # Decide at sending time: an earlier queued attempt may have failed.
        at = time.time()
        message = alarm_message(HOST, pending.events, _repeats, at)
        if message is not None and await _send(client, settings, message):
            if _repeats is not None:
                _repeats.sent(pending.events, at)


async def _answers(client: httpx.AsyncClient, url: str) -> bool:
    try:
        # A dashboard behind an http->https redirect or a proxy still answers.
        # Only here: a redirected ntfy POST would be re-sent as an empty GET, so
        # sends keep failing loudly instead.
        response: httpx.Response = await client.get(
            url.rstrip("/") + "/api/version",
            timeout=WATCH_TIMEOUT,
            follow_redirects=True,
        )
    except httpx.HTTPError:
        return False
    except Exception:
        core.logger.exception("ntfy: cannot check %s", url)
        return False
    if response.status_code != 200:
        return False
    # A proxy's login/error page can also return 200 after a redirect.
    try:
        payload = response.json()
    except ValueError:
        return False
    return (
        isinstance(payload, dict)
        and isinstance(payload.get("version"), str)
        and bool(payload["version"].strip())
    )


async def _watcher(client: httpx.AsyncClient, watch: Watch) -> None:
    peer: PeerState = PeerState(watch)
    while True:
        message: Message | None = peer.observe(
            await _answers(client, watch.url), time.time()
        )
        if message is not None:
            _put(message)
        await asyncio.sleep(WATCH_INTERVAL)


async def notifier(settings: Settings) -> None:
    """Background task (started only with a notify.json): send queued messages
    and watch the other dashboards, for as long as the server runs."""
    global _queue, _repeats
    _queue = asyncio.Queue(QUEUE_LIMIT)
    _repeats = Repeats(settings.repeat_quiet_hours)
    try:
        async with httpx.AsyncClient() as client:
            await asyncio.gather(
                _sender(client, settings),
                *(_watcher(client, watch) for watch in settings.watch),
            )
    except asyncio.CancelledError:
        # Shutdown: messages still queued are dropped; say so, as for any drop.
        if _queue.qsize():
            core.logger.warning(
                "ntfy: shutting down, %d queued notification(s) not sent",
                _queue.qsize(),
            )
        raise
    except Exception:
        # Nothing else would say so: the task's result is read only at shutdown.
        core.logger.exception("ntfy: notifications stopped until the next restart")
        raise
    finally:
        _queue, _repeats = None, None


# ---------------------------------------------------------------------------
# Setup (python/server.py --setup-notify / --test-notify)
# ---------------------------------------------------------------------------


def send_test(settings: Settings) -> str | None:
    """Send a test message now (sync); None on success, else why it failed."""
    try:
        httpx.post(
            **_publish_request(
                settings,
                Message(HOST, f"Test from Horatio on {HOST}: notifications work", 3),
            )
        ).raise_for_status()
    except Exception as error:
        return str(error) or type(error).__name__
    return None


def _subscribe_hint(settings: Settings) -> str:
    server, _, topic = settings.url.rpartition("/")
    parts = urlsplit(server)
    # Sending to this box's own ntfy by localhost needs no name lookup; the
    # phone reaches the same server by the box's own address.
    if parts.hostname in ("localhost", "127.0.0.1", "::1"):
        server = f"{parts.scheme}://<this box's address>" + (
            f":{parts.port}" if parts.port else ""
        )
    where: str = (
        ""
        if server == PUBLIC_SERVER
        else f', tick "Use another server" and enter {server}'
    )
    return f"In the ntfy phone app: tap +, enter the topic {topic}{where}."


def setup(path: Path | None = None, ask: Callable[[str], str] = input) -> None:
    """Ask where notifications go, write notify.json, send a test message."""
    path = path or NOTIFY_FILE
    # A root-owned notify.json (0600) cannot be read by the dashboard, which then
    # cannot start; install.sh refuses root for the same reason.
    if os.geteuid() == 0:
        sys.exit(
            "Run --setup-notify as the user the dashboard runs as, not root or sudo."
        )
    old: Settings | None
    try:
        old = load_settings(path)
    except ValueError as error:
        print(f"Replacing an unusable file: {error}")
        old = None
    old_server, _, old_topic = old.url.rpartition("/") if old else ("", "", "")
    print("Where should alarm notifications go?")
    print("  1) your own ntfy server")
    print("  2) ntfy.sh, the free public server. Anyone who knows the topic name")
    print("     can read it, so it gets a long random name.")
    print("  3) nowhere: turn notifications off")
    choice: str = ask("Choice [1/2/3]: ").strip()
    if choice == "3":
        if path.exists():
            path.unlink()
            print(f"Removed {path}. Restart the dashboard to stop notifications.")
        else:
            print("Notifications are off.")
        return
    if choice == "2":
        server: str = PUBLIC_SERVER
        default: str = (
            old_topic
            if old_server == PUBLIC_SERVER
            else "horatio-" + secrets.token_urlsafe(12)
        )
        print("To share one topic between boxes, paste the other box's topic here.")
    elif choice == "1":
        server = (
            ask(f"Server address{f' [{old_server}]' if old_server else ''}: ").strip()
            or old_server
        ).rstrip("/")
        default = old_topic or "horatio"
    else:
        sys.exit("No change: choose 1, 2 or 3.")
    topic: str = ask(f"Topic [{default}]: ").strip() or default
    if not TOPIC.fullmatch(topic):
        sys.exit("Not saved: a topic is 1-64 letters, digits, - or _ (no / or spaces).")
    # Credentials follow their server origin, not a newly selected server.
    saved_token = ""
    if old and _http_url(server):
        previous, chosen = httpx.URL(old.url), httpx.URL(server)
        if (previous.scheme, previous.host, previous.port) == (
            chosen.scheme,
            chosen.host,
            chosen.port,
        ):
            saved_token = old.token or ""
    token: str = ask(
        "Access token, if the server requires one"
        f"{' [keep the saved one; none to clear]' if saved_token else ' (empty for none)'}: "
    ).strip()
    token = "" if token.lower() == "none" else token or saved_token
    current: str = ", ".join(w.url for w in old.watch) if old else ""
    print("Other Horatio dashboards to watch: you are told when one stops answering.")
    answer: str = ask(
        "Their addresses, comma-separated, e.g. http://nas:8080"
        f"{f' [{current}; none to clear]' if current else ' (empty for none)'}: "
    ).strip()
    urls: list[str] = (
        []
        if answer.lower() == "none"
        else [u.strip() for u in (answer or current).split(",") if u.strip()]
    )
    # A name given by hand to a dashboard still watched is kept.
    names: dict[str, str] = {w.url: w.name for w in old.watch} if old else {}
    raw: dict[str, Any] = {
        "url": f"{server}/{topic}",
        "token": token or None,
        # Not asked; kept from the old file (edit it by hand to change it).
        "repeat_quiet_hours": old.repeat_quiet_hours if old else 24,
        "watch": [
            {"name": names.get(u) or urlsplit(u).hostname or u, "url": u} for u in urls
        ],
    }
    try:
        settings: Settings = parse_settings(raw)
    except ValueError as error:
        sys.exit(f"Not saved: {error}")
    core._atomic_write(path, (json.dumps(raw, indent=2) + "\n").encode(), 0o600)
    print(f"Saved {path}.")
    failure: str | None = send_test(settings)
    print(
        "Sent a test notification."
        if failure is None
        else f"The test notification failed: {failure}"
    )
    print(_subscribe_hint(settings))
    print("Restart the dashboard to apply: sudo systemctl restart horatio")


def test(path: Path | None = None) -> None:
    try:
        settings: Settings | None = load_settings(path)
    except ValueError as error:
        sys.exit(str(error))
    if settings is None:
        sys.exit(f"No {path or NOTIFY_FILE}: run --setup-notify first.")
    failure: str | None = send_test(settings)
    if failure is not None:
        sys.exit(f"Test notification failed: {failure}")
    print(f"Sent a test notification to {settings.url}.")
