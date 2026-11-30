"""Phone notifications (notify.py): notify.json, the messages, the watched
dashboards, sending, --setup-notify, and the service checks' down/up events."""

from __future__ import annotations

import asyncio
import json
import stat
import time
from collections import deque
from pathlib import Path
from typing import Any

import httpx
import pytest


def test_parse_settings() -> None:
    from horatio import notify

    settings = notify.parse_settings(
        {
            "url": "https://ntfy.sh/horatio-abc/",
            "watch": [
                {"name": "bodel", "url": "http://bodel:8080"},
                {"url": "http://router.internal:8080"},
            ],
        }
    )
    assert settings == notify.Settings(
        "https://ntfy.sh/horatio-abc",
        None,
        (
            notify.Watch("bodel", "http://bodel:8080"),
            notify.Watch("router.internal", "http://router.internal:8080"),
        ),
    ), "a trailing slash is dropped; a watch without a name is named by its host"
    assert (
        notify.parse_settings({"url": "http://bodel:2586/h", "token": ""}).token is None
    )
    for bad in (
        [],
        {},
        {"url": "https://ntfy.sh"},  # no topic
        {"url": "ntfy.sh/topic"},
        {"url": "https://ntfy.sh/t", "token": 5},
        {"url": "https://ntfy.sh/t", "watch": ["http://bodel:8080"]},
        {"url": "https://ntfy.sh/t", "watch": [{"url": "bodel:8080"}]},
    ):
        with pytest.raises(ValueError):
            notify.parse_settings(bad)


def test_load_settings(tmp_path: Path) -> None:
    from horatio import notify

    path = tmp_path / "notify.json"
    assert notify.load_settings(path) is None, "no file: notifications are off"
    path.write_text('{"url": "https://ntfy.sh/t"}')
    assert notify.load_settings(path) == notify.Settings("https://ntfy.sh/t", None, ())
    path.write_text("{not json")
    with pytest.raises(ValueError, match="notify.json"):
        notify.load_settings(path)


def test_duration() -> None:
    from horatio import notify

    assert [
        notify.duration(s) for s in (-5, 45, 60, 2220, 7500, 3 * 86400 + 4 * 3600)
    ] == [
        "0 s",
        "45 s",
        "1 min",
        "37 min",
        "2 h 5 min",
        "3 d 4 h",
    ]


def test_alarm_message() -> None:
    from horatio import notify

    assert notify.alarm_message("serverus", []) is None
    quiet = [
        {"event": "raised", "text": "already wrong", "initial": True},
        {"event": "changed", "text": "sde: reallocated=48", "was": 40},
        {"event": "boot"},
        {"event": "gap"},
        {"event": "retired", "text": "x"},
        {"event": "reviewed", "text": "x"},
        {"event": "expired", "text": "x"},
    ]
    assert notify.alarm_message("serverus", quiet) is None, (
        "alarms open before tracking began, value changes and operator actions "
        "are not sent"
    )

    one = notify.alarm_message(
        "serverus", [{"event": "raised", "key": "fan/1", "text": "FAN1: 0 RPM"}]
    )
    assert one == notify.Message("serverus", "Alarm: FAN1: 0 RPM", 4)

    many = notify.alarm_message(
        "bodel",
        [
            {"event": "raised", "text": "tank 91% full", "severity": "warning"},
            {"event": "cleared", "text": "FAN1: 0 RPM", "active_for_s": 7500},
            {"event": "cleared", "key": "service/immich"},
            {"event": "reopened", "text": "sdb: unreadable"},
            {"event": "changed", "reason": "severity", "text": "tank 96% full"},
            {
                "event": "changed",
                "reason": "severity",
                "severity": "warning",
                "text": "plugin nas",
            },
            {"event": "boot"},
        ],
    )
    assert many == notify.Message(
        "bodel: 6 alarm changes",
        "\n".join(
            [
                "Warning: tank 91% full",
                "Cleared (after 2 h 5 min): FAN1: 0 RPM",
                "Cleared: service/immich",
                "Alarm: sdb: unreadable",
                "Now an alarm: tank 96% full",
                "Now a warning: plugin nas",
            ]
        ),
        4,
    ), "one message per pass, one line per change, the highest priority wins"
    warning = notify.alarm_message(
        "bodel", [{"event": "raised", "text": "full", "severity": "warning"}]
    )
    assert warning is not None and warning.priority == 3


def test_peer_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import notify

    monkeypatch.setattr(notify, "HOST", "serverus")
    peer = notify.PeerState(notify.Watch("bodel", "http://bodel:8080"))
    start = 1_800_000_000.0
    first_miss = time.strftime("%H:%M", time.localtime(start + 180))
    assert peer.observe(True, start) is None
    assert peer.observe(False, start + 60) is None
    assert peer.observe(True, start + 120) is None, "two misses then an answer: quiet"
    assert peer.observe(False, start + 180) is None
    assert peer.observe(False, start + 240) is None
    down = peer.observe(False, start + 300)
    assert down == notify.Message(
        "serverus", f"bodel not responding since {first_miss} (http://bodel:8080)", 4
    ), "the third miss in a row; the time is the first miss"
    assert peer.observe(False, start + 360) is None, "said once, not every minute"
    assert peer.observe(True, start + 180 + 2220) == notify.Message(
        "serverus", "bodel is back after 37 min", 2
    )
    assert peer.observe(True, start + 3000) is None


def test_publish_request() -> None:
    from horatio import notify

    request = notify._publish_request(
        notify.Settings("http://bodel:2586/horatio", "tk_secret", ()),
        notify.Message("serverus", "Alarm: FAN1: 0 RPM", 4),
    )
    assert request == {
        "url": "http://bodel:2586",
        "json": {
            "topic": "horatio",
            "title": "serverus",
            "message": "Alarm: FAN1: 0 RPM",
            "priority": 4,
            "tags": ["rotating_light"],
        },
        "headers": {"Authorization": "Bearer tk_secret"},
        "timeout": notify.SEND_TIMEOUT,
    }, "ntfy's JSON form at the server root, so a title needs no header encoding"
    plain = notify._publish_request(
        notify.Settings("https://ntfy.sh/t", None, ()), notify.Message("h", "x", 2)
    )
    assert plain["url"] == "https://ntfy.sh" and plain["headers"] == {}


def test_notifier_sends_and_watches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The background task delivers queued alarm messages, logs and drops one that
    fails, and reports a watched dashboard that stops answering."""
    from horatio import notify

    monkeypatch.setattr(notify, "HOST", "serverus")
    monkeypatch.setattr(notify, "WATCH_INTERVAL", 0.0)
    posted: list[dict[str, Any]] = []
    fail_next: list[bool] = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "bodel":
            return httpx.Response(503)
        body = json.loads(request.content)
        if fail_next and fail_next.pop():
            return httpx.Response(500)
        posted.append(body)
        return httpx.Response(200)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        notify.httpx,
        "AsyncClient",
        lambda: real_client(transport=httpx.MockTransport(handler)),
    )
    settings = notify.Settings(
        "https://ntfy.sh/topic", None, (notify.Watch("bodel", "http://bodel:8080"),)
    )
    raised = [{"event": "raised", "text": "FAN1: 0 RPM"}]

    async def run() -> None:
        task = asyncio.create_task(notify.notifier(settings))
        while notify._queue is None:
            await asyncio.sleep(0)
        notify.alarm_events(raised)  # its post fails: logged, not retried
        notify.alarm_events(raised)
        for _ in range(200):
            if len(posted) == 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert len(posted) == 2
    assert posted[0]["message"] == "Alarm: FAN1: 0 RPM", "the first copy failed"
    assert posted[1]["message"].startswith("bodel not responding since ")
    assert {p["topic"] for p in posted} == {"topic"}
    assert notify._queue is None, "the queue goes with the task"
    notify.alarm_events(raised)  # no task: nothing to do, no error


def test_without_notify_json_nothing_is_queued() -> None:
    from horatio import notify

    assert notify._queue is None
    notify.alarm_events([{"event": "raised", "text": "x"}])


def test_setup_writes_private_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from horatio import notify

    sent: list[notify.Settings] = []
    monkeypatch.setattr(notify, "send_test", lambda s: sent.append(s))
    path = tmp_path / "notify.json"

    def answers(*replies: str) -> Any:
        queue = deque(replies)
        return lambda prompt: queue.popleft()

    # ntfy.sh: a random topic is offered and kept on an empty answer.
    notify.setup(
        path, answers("1", "", "", "http://bodel:8080, http://router.internal:8080")
    )
    saved = json.loads(path.read_text())
    assert saved["url"].startswith("https://ntfy.sh/horatio-")
    assert len(saved["url"]) > len("https://ntfy.sh/horatio-") + 12
    assert saved["token"] is None
    assert saved["watch"] == [
        {"name": "bodel", "url": "http://bodel:8080"},
        {"name": "router.internal", "url": "http://router.internal:8080"},
    ]
    assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, "the topic is a secret"
    assert sent == [notify.parse_settings(saved)]
    out = capsys.readouterr().out
    assert "enter the topic horatio-" in out and "Use another server" not in out

    # Run again: the topic and the watch list are kept by default, so a second
    # box can be given the same topic by pasting it.
    notify.setup(path, answers("1", "", "", ""))
    assert json.loads(path.read_text()) == saved
    notify.setup(path, answers("1", "horatio-shared", "", "none"))
    assert json.loads(path.read_text()) == {
        "url": "https://ntfy.sh/horatio-shared",
        "token": None,
        "watch": [],
    }

    # Own server, with a token.
    notify.setup(path, answers("2", "http://bodel:2586/", "horatio", "tk_abc", ""))
    assert json.loads(path.read_text()) == {
        "url": "http://bodel:2586/horatio",
        "token": "tk_abc",
        "watch": [],
    }
    assert (
        'tick "Use another server" and enter http://bodel:2586'
        in capsys.readouterr().out
    )

    # Off removes the file.
    notify.setup(path, answers("3"))
    assert not path.exists()

    # Nonsense saves nothing.
    with pytest.raises(SystemExit):
        notify.setup(path, answers("2", "", "", "", ""))
    with pytest.raises(SystemExit):
        notify.setup(path, answers("4"))
    assert not path.exists()


def test_service_alarm_events() -> None:
    from horatio import services

    targets = [
        services.HttpTarget("immich", "http://box:2283/", None, False),
        services.HttpTarget("quiet", "http://box:1/", None, False, False),
        services.HttpTarget("new", "http://box:2/", None, False),
    ]
    rounds: deque[services.ServiceRound] = deque(
        [
            (1000.0, {"immich": True, "quiet": True}),
            (1060.0, {"immich": True, "quiet": True}),
        ]
    )
    down = {
        "immich": {"ok": False, "error": "status 502"},
        "quiet": {"ok": False, "error": "timeout"},
        "new": {"ok": False, "error": "timeout"},
    }
    assert services.service_alarm_events(rounds, down, 1120.0, targets) == [
        {
            "event": "raised",
            "key": "service/immich",
            "text": "immich: down (status 502)",
        }
    ], '"alarm": false targets and targets never checked before are not news'
    rounds.append((1120.0, {"immich": False, "quiet": False, "new": False}))
    rounds.append((1180.0, {"quiet": True}))  # a round that skipped immich
    assert (
        services.service_alarm_events(
            rounds, {"immich": {"ok": False}}, 1240.0, targets
        )
        == []
    ), "still down: nothing new"
    rounds.append((1240.0, {"immich": False}))
    assert services.service_alarm_events(
        rounds, {"immich": {"ok": True}, "new": {"ok": True}}, 1900.0, targets
    ) == [
        {
            "event": "cleared",
            "key": "service/immich",
            "text": "immich: down",
            "active_for_s": 780,
        },
        {
            "event": "cleared",
            "key": "service/new",
            "text": "new: down",
            "active_for_s": 780,
        },
    ]
