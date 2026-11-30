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
                {"name": "nas", "url": "http://nas:8080"},
                {"url": "http://router.internal:8080"},
            ],
        }
    )
    assert settings == notify.Settings(
        "https://ntfy.sh/horatio-abc",
        None,
        (
            notify.Watch("nas", "http://nas:8080"),
            notify.Watch("router.internal", "http://router.internal:8080"),
        ),
    ), "a trailing slash is dropped; a watch without a name is named by its host"
    assert (
        notify.parse_settings({"url": "http://nas:2586/h", "token": ""}).token is None
    )
    for bad in (
        [],
        {},
        {"url": "https://ntfy.sh"},  # no topic
        {"url": "ntfy.sh/topic"},
        {"url": "https://ntfy.sh/t", "token": 5},
        {"url": "https://ntfy.sh/t", "watch": ["http://nas:8080"]},
        {"url": "https://ntfy.sh/t", "watch": [{"url": "nas:8080"}]},
        # Typos httpx would only refuse when sending, killing every later send.
        {"url": "http://nas:25x6/t"},
        {"url": "http:///t"},
        {"url": "https://ntfy.sh/t", "watch": [{"url": "http://nas:80a"}]},
        {"url": "https://ntfy.sh/t", "token": "tk_\u00e9"},  # not a header value
        {"url": "https://ntfy.sh/t", "repeat_quiet_hours": -1},
        {"url": "https://ntfy.sh/t", "repeat_quiet_hours": True},
        {"url": "https://ntfy.sh/t", "repeat_quiet_hours": "24"},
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

    assert notify.alarm_message("box1", []) is None
    quiet = [
        {"event": "raised", "text": "already wrong", "initial": True},
        {"event": "changed", "text": "sde: reallocated=48", "was": 40},
        {"event": "boot"},
        {"event": "gap"},
        {"event": "retired", "text": "x"},
        {"event": "reviewed", "text": "x"},
        {"event": "expired", "text": "x"},
    ]
    assert notify.alarm_message("box1", quiet) is None, (
        "alarms open before tracking began, value changes and operator actions "
        "are not sent"
    )

    one = notify.alarm_message(
        "box1", [{"event": "raised", "key": "fan/1", "text": "FAN1: 0 RPM"}]
    )
    assert one == notify.Message("box1", "Alarm: FAN1: 0 RPM", 4)

    many = notify.alarm_message(
        "nas",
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
        "nas: 6 alarm changes",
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
        "nas", [{"event": "raised", "text": "full", "severity": "warning"}]
    )
    assert warning is not None and warning.priority == 3


def test_repeats_are_quiet_within_the_window() -> None:
    """An alarm that keeps coming back buzzes once per window; the returns in
    between are sent silently. A latched fault returning is always loud."""
    from horatio import notify

    repeats = notify.Repeats(24)
    unit = {"event": "raised", "source": "state", "key": "unit/x", "text": "x failed"}
    hour = 3600.0

    def send(event: dict[str, Any], at: float) -> notify.Message | None:
        return notify.alarm_message("box1", [event], repeats, at)

    assert send(unit, 0) == notify.Message("box1", "Alarm: x failed", 4)
    assert send({**unit, "event": "cleared"}, hour) == notify.Message(
        "box1", "Cleared: x failed", 2
    )
    assert send(unit, 2 * hour) == notify.Message("box1", "Alarm again: x failed", 2)
    assert send(unit, 23 * hour) == notify.Message("box1", "Alarm again: x failed", 2)
    assert send(unit, 24.5 * hour) == notify.Message("box1", "Alarm: x failed", 4), (
        "once per window, counted from the last loud one"
    )
    other = {**unit, "source": "dashboard"}
    assert send(other, 25 * hour) == notify.Message("box1", "Alarm: x failed", 4), (
        "the same key from another source is another alarm"
    )
    warning = {**unit, "key": "card/nas.jobs", "severity": "warning", "text": "jobs"}
    assert send(warning, 0) == notify.Message("box1", "Warning: jobs", 3)
    assert send(warning, hour) == notify.Message("box1", "Warning again: jobs", 2)
    latched = {**unit, "event": "reopened", "reason": "fault_returned"}
    assert send(latched, 25.5 * hour) == notify.Message("box1", "Alarm: x failed", 4), (
        "a returning latched fault"
    )
    assert send(latched, 26 * hour) == notify.Message("box1", "Alarm: x failed", 4), (
        "is never quiet"
    )
    evidence = {
        **unit,
        "key": "journal/ab",
        "event": "reopened",
        "reason": "new_evidence",
    }
    assert send(evidence, 0) == notify.Message("box1", "Alarm: x failed", 4)
    assert send(evidence, hour) == notify.Message("box1", "Alarm again: x failed", 2)
    lapsed = {**evidence, "reason": "evidence_unavailable"}
    assert send(lapsed, 30 * hour) is None, "nothing happened: not news"
    assert notify.alarm_message("box1", [unit, unit]) == notify.Message(
        "box1: 2 alarm changes", "Alarm: x failed\nAlarm: x failed", 4
    ), "without a Repeats (tests, a window of 0) every return is loud"
    never = notify.Repeats(0)
    assert notify.alarm_message("box1", [unit], never, 0) == notify.Message(
        "box1", "Alarm: x failed", 4
    )
    assert notify.alarm_message("box1", [unit], never, 1) == notify.Message(
        "box1", "Alarm: x failed", 4
    )


def test_peer_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from horatio import notify

    monkeypatch.setattr(notify, "HOST", "box1")
    peer = notify.PeerState(notify.Watch("nas", "http://nas:8080"))
    start = 1_800_000_000.0
    first_miss = time.strftime("%H:%M", time.localtime(start + 180))
    assert peer.observe(True, start) is None
    assert peer.observe(False, start + 60) is None
    assert peer.observe(True, start + 120) is None, "two misses then an answer: quiet"
    assert peer.observe(False, start + 180) is None
    assert peer.observe(False, start + 240) is None
    down = peer.observe(False, start + 300)
    assert down == notify.Message(
        "box1", f"nas not responding since {first_miss} (http://nas:8080)", 4
    ), "the third miss in a row; the time is the first miss"
    assert peer.observe(False, start + 360) is None, "said once, not every minute"
    assert peer.observe(True, start + 180 + 2220) == notify.Message(
        "box1", "nas is back after 37 min", 2
    )
    assert peer.observe(True, start + 3000) is None


def test_publish_request() -> None:
    from horatio import notify

    request = notify._publish_request(
        notify.Settings("http://nas:2586/horatio", "tk_secret", ()),
        notify.Message("box1", "Alarm: FAN1: 0 RPM", 4),
    )
    assert request == {
        "url": "http://nas:2586",
        "json": {
            "topic": "horatio",
            "title": "box1",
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


def test_watch_follows_redirects() -> None:
    """A watched dashboard behind an http->https redirect or a proxy answers;
    one that only ever redirects (a loop) does not."""
    from horatio import notify

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "http" and request.url.host == "nas":
            return httpx.Response(
                301, headers={"location": f"https://nas{request.url.path}"}
            )
        if request.url.host == "loop":
            return httpx.Response(302, headers={"location": str(request.url)})
        return httpx.Response(200, json={"version": "0.5.0"})

    async def check(url: str) -> bool:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await notify._answers(client, url)

    assert asyncio.run(check("http://nas:8080/"))
    assert not asyncio.run(check("http://loop:8080"))


def test_notifier_sends_and_watches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The background task delivers queued alarm messages, logs and drops one that
    fails, and reports a watched dashboard that stops answering."""
    from horatio import notify

    monkeypatch.setattr(notify, "HOST", "box1")
    monkeypatch.setattr(notify, "WATCH_INTERVAL", 0.0)
    posted: list[dict[str, Any]] = []
    fail_next: list[bool] = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "nas":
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
        "https://ntfy.sh/topic", None, (notify.Watch("nas", "http://nas:8080"),)
    )
    raised = [{"event": "raised", "text": "FAN1: 0 RPM"}]

    async def run() -> None:
        task = asyncio.create_task(notify.notifier(settings))
        while notify._queue is None:
            await asyncio.sleep(0)
        notify.alarm_events(raised)  # its post fails: logged, not retried
        # Another alarm: the same one again would be a quiet repeat.
        notify.alarm_events([{**raised[0], "key": "fan/2"}])
        for _ in range(200):
            if len(posted) == 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert len(posted) == 2
    assert posted[0]["message"] == "Alarm: FAN1: 0 RPM", "the first copy failed"
    assert posted[1]["message"].startswith("nas not responding since ")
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
    monkeypatch.setattr(notify.os, "geteuid", lambda: 1000)
    path = tmp_path / "notify.json"

    def answers(*replies: str) -> Any:
        queue = deque(replies)
        return lambda prompt: queue.popleft()

    # ntfy.sh: a random topic is offered and kept on an empty answer.
    notify.setup(
        path, answers("1", "", "", "http://nas:8080, http://router.internal:8080")
    )
    saved = json.loads(path.read_text())
    assert saved["url"].startswith("https://ntfy.sh/horatio-")
    assert len(saved["url"]) > len("https://ntfy.sh/horatio-") + 12
    assert saved["token"] is None
    assert saved["watch"] == [
        {"name": "nas", "url": "http://nas:8080"},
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
        "repeat_quiet_hours": 24,
        "watch": [],
    }

    # Own server, with a token.
    notify.setup(path, answers("2", "http://nas:2586/", "horatio", "tk_abc", ""))
    assert json.loads(path.read_text()) == {
        "url": "http://nas:2586/horatio",
        "token": "tk_abc",
        "repeat_quiet_hours": 24,
        "watch": [],
    }
    assert (
        'tick "Use another server" and enter http://nas:2586' in capsys.readouterr().out
    )

    # A name given by hand survives a rerun that keeps that dashboard.
    notify.setup(path, answers("2", "", "", "tk_abc", "http://nas:8080"))
    edited = json.loads(path.read_text())
    edited["watch"][0]["name"] = "storage"
    path.write_text(json.dumps(edited))
    notify.setup(
        path, answers("2", "", "", "tk_abc", "http://nas:8080, http://pi:8080")
    )
    assert json.loads(path.read_text())["watch"] == [
        {"name": "storage", "url": "http://nas:8080"},
        {"name": "pi", "url": "http://pi:8080"},
    ]

    # Sending to this box's own server by localhost: the phone is told to use
    # the box's address instead.
    notify.setup(path, answers("2", "http://localhost:2586", "", "", "none"))
    assert "enter http://<this box's address>:2586" in capsys.readouterr().out
    assert json.loads(path.read_text())["token"] == "tk_abc", (
        "an empty answer keeps the saved token"
    )
    notify.setup(path, answers("2", "", "", "none", "none"))
    assert json.loads(path.read_text())["token"] is None, "none clears it"

    # Off removes the file.
    notify.setup(path, answers("3"))
    assert not path.exists()

    # Nonsense saves nothing.
    with pytest.raises(SystemExit):
        notify.setup(path, answers("2", "", "", "", ""))
    with pytest.raises(SystemExit):
        notify.setup(path, answers("4"))
    assert not path.exists()


def test_setup_refuses_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A root-owned 0600 notify.json would stop the dashboard from starting."""
    from horatio import notify

    monkeypatch.setattr(notify.os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit, match="not root"):
        notify.setup(tmp_path / "notify.json", lambda prompt: "1")
    assert not (tmp_path / "notify.json").exists()


def test_send_test_reports_any_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed test message is reported, never a traceback that would stop
    install.sh after notify.json was saved."""
    from horatio import notify

    def refuse(**kwargs: Any) -> None:
        raise RuntimeError("refused")

    monkeypatch.setattr(notify.httpx, "post", refuse)
    assert notify.send_test(notify.Settings("https://ntfy.sh/t", None, ())) == "refused"


def test_notifier_survives_a_send_that_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """An error that is not an HTTP error costs one message, not the task."""
    from horatio import notify

    posted: list[str] = []
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("unexpected")
        posted.append(json.loads(request.content)["message"])
        return httpx.Response(200)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        notify.httpx,
        "AsyncClient",
        lambda: real_client(transport=httpx.MockTransport(handler)),
    )

    async def run() -> None:
        task = asyncio.create_task(
            notify.notifier(notify.Settings("https://ntfy.sh/t", None, ()))
        )
        while notify._queue is None:
            await asyncio.sleep(0)
        notify.alarm_events([{"event": "raised", "key": "a", "text": "first"}])
        notify.alarm_events([{"event": "raised", "key": "b", "text": "second"}])
        for _ in range(200):
            if posted:
                break
            await asyncio.sleep(0.01)
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert posted == ["Alarm: second"]


def test_long_messages_are_cut() -> None:
    from horatio import notify

    events = [
        {"event": "raised", "text": f"alarm {i:03} " + "x" * 100} for i in range(60)
    ]
    message = notify.alarm_message("box1", events)
    assert message is not None
    assert len(message.body.encode()) <= notify.BODY_LIMIT
    lines = message.body.split("\n")
    assert lines[0].startswith("Alarm: alarm 000")
    assert lines[-1] == f"+{60 - (len(lines) - 1)} more on the dashboard"
    huge = notify.alarm_message("box1", [{"event": "raised", "text": "y" * 9000}])
    assert huge is not None and len(huge.body.encode()) <= notify.BODY_LIMIT
    short = notify.alarm_message("box1", events[:3])
    assert short is not None and "more on the dashboard" not in short.body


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
