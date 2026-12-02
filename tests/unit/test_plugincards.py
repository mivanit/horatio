"""Plugin cards: config entries, the output contract and its failure reports,
the script runner, state, and the API, alarm and history views built from it."""

from __future__ import annotations

import asyncio
import json
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ENTRY: dict[str, Any] = {"id": "nas", "plugin": "nas.sh"}


def entry(**changes: Any) -> Any:
    from horatio import plugincards

    return plugincards.read_plugin_entries({"plugin_cards": [{**ENTRY, **changes}]})[0]


def write_script(folder: Path, name: str, body: str, mode: int = 0o755) -> Path:
    path = folder / name
    path.write_text(body)
    path.chmod(mode)
    return path


def alive(pid: int) -> bool:
    """Running, not merely a zombie waiting for its parent."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return False
    return fields[0] != "Z"


def output(*cards: dict[str, Any]) -> bytes:
    return json.dumps({"schema": 1, "cards": list(cards)}).encode()


# ============================================================================
# Config
# ============================================================================


def test_read_plugin_entries_defaults_and_full_entry() -> None:
    from horatio import plugincards

    assert plugincards.read_plugin_entries({}) == []
    assert plugincards.read_plugin_entries({"plugin_cards": None}) == []
    got = plugincards.read_plugin_entries(
        {
            "plugin_cards": [
                ENTRY,
                {
                    "id": "load",
                    "plugin": "examples/load.sh",
                    "title": "Load",
                    "info": "Configured help",
                    "interval": 30,
                    "timeout": 2.5,
                    "history": True,
                    "args": ["4", "a b;c"],
                    "options": {"x": 1},
                    "unknown_key": "ignored",
                },
            ]
        }
    )
    assert got == [
        plugincards.PluginEntry("nas", "nas.sh", "nas", 60.0, 10.0, False, (), {}),
        plugincards.PluginEntry(
            "load",
            "examples/load.sh",
            "Load",
            30.0,
            2.5,
            True,
            ("4", "a b;c"),
            {"x": 1},
            "Configured help",
        ),
    ]


@pytest.mark.parametrize(
    ("raw", "words"),
    [
        ({"plugin_cards": {}}, "got {}"),
        ({"plugin_cards": ["x"]}, 'got entry "x"'),
        ({"plugin_cards": [{"plugin": "a.sh"}]}, "id must match"),
        ({"plugin_cards": [{"id": "Bad", "plugin": "a.sh"}]}, "id must match"),
        ({"plugin_cards": [{"id": "a.b", "plugin": "a.sh"}]}, "id must match"),
        ({"plugin_cards": [ENTRY, ENTRY]}, "two entries have the id 'nas'"),
        ({"plugin_cards": [{"id": "a", "plugin": "../x.sh"}]}, "plugin must be"),
        ({"plugin_cards": [{"id": "a", "plugin": "sub/x.sh"}]}, "plugin must be"),
        ({"plugin_cards": [{**ENTRY, "title": ""}]}, "title must be"),
        ({"plugin_cards": [{**ENTRY, "info": 5}]}, "info must be a string or null"),
        ({"plugin_cards": [{**ENTRY, "interval": 5}]}, "interval must be"),
        ({"plugin_cards": [{**ENTRY, "interval": True}]}, "interval must be"),
        ({"plugin_cards": [{**ENTRY, "timeout": 61}]}, "timeout must be"),
        ({"plugin_cards": [{**ENTRY, "history": "yes"}]}, "history must be"),
        ({"plugin_cards": [{**ENTRY, "args": "x"}]}, "args must be"),
        ({"plugin_cards": [{**ENTRY, "args": [1]}]}, "args must be"),
        ({"plugin_cards": [{**ENTRY, "options": []}]}, "options must be"),
    ],
)
def test_read_plugin_entries_rejects(raw: dict[str, Any], words: str) -> None:
    from horatio import plugincards

    with pytest.raises(SystemExit) as caught:
        plugincards.read_plugin_entries(raw)
    message = str(caught.value)
    assert "plugin_cards must be a list" in message
    assert words in message


def test_config_info_uses_the_same_text_limits_and_scrubbing() -> None:
    assert entry(info="Help\x00\x1b\x9b\u202e\u2066" + "x" * 700).info == (
        "Help" + "�" * 5 + "x" * 591
    )


def test_launch_argv(tmp_path: Path) -> None:
    from horatio import plugincards

    assert plugincards.launch_argv(entry(plugin="x.py", args=["-v"]), tmp_path) == [
        sys.executable,
        "-I",
        str(tmp_path / "x.py"),
        "-v",
    ]
    assert plugincards.launch_argv(entry(args=["a b"]), tmp_path) == [
        str(tmp_path / "nas.sh"),
        "a b",
    ]


def test_example_config_has_no_entries() -> None:
    """The background-task tests count tasks with the example config."""
    from horatio import plugincards

    assert plugincards.ENTRIES == []
    assert plugincards.alarm_rows() is None


# ============================================================================
# The output contract
# ============================================================================


def test_parse_output_full_card() -> None:
    from horatio import plugincards

    cards = plugincards.parse_output(
        output(
            {
                "id": "queue",
                "title": "NAS queue",
                "level": "warning",
                "summary": "12 jobs queued",
                "info": "Jobs waiting for a worker.",
                "wide": True,
                "series": {
                    "depth": {"value": 12, "label": "Queue depth", "unit": "jobs"},
                    "disk": {"value": 71.5},
                    "gone": {"value": None},
                },
                "widgets": [
                    {"type": "stat", "series": "depth"},
                    {"type": "meter", "series": "disk"},
                    {
                        "type": "chart",
                        "title": "T",
                        "series": ["disk", "gone"],
                        "min": 0,
                    },
                    {
                        "type": "rows",
                        "rows": [{"label": "w", "text": "idle", "level": "ok"}],
                    },
                ],
            }
        ),
        "NAS",
    )
    assert cards == [
        {
            "id": "queue",
            "title": "NAS queue",
            "summary": "12 jobs queued",
            "info": "Jobs waiting for a worker.",
            "level": "warning",
            "wide": True,
            "series": {
                "depth": {"value": 12, "label": "Queue depth", "unit": "jobs"},
                "disk": {"value": 71.5, "label": "disk", "unit": ""},
                "gone": {"value": None, "label": "gone", "unit": ""},
            },
            "widgets": [
                {"type": "stat", "series": "depth"},
                {"type": "meter", "series": "disk", "max": 100},
                {
                    "type": "chart",
                    "title": "T",
                    "series": ["disk", "gone"],
                    "min": 0,
                    "max": None,
                },
                {
                    "type": "rows",
                    "title": None,
                    "rows": [{"label": "w", "text": "idle", "level": "ok"}],
                },
            ],
        }
    ]
    assert isinstance(cards[0]["series"]["depth"]["value"], int), "integers stay exact"


def test_parse_output_defaults_and_trimming() -> None:
    from horatio import plugincards

    (card,) = plugincards.parse_output(
        output(
            {
                "id": "load",
                "summary": "x" * 500,
                "info": "i" * 700,
                "series": {
                    "1m": {"value": 0.5, "label": "a\x00b\ud800"},
                    "5m": {"value": 0},
                },
            }
        ),
        "Entry title",
    )
    assert card["title"] == "Entry title"
    assert card["level"] == "ok"
    assert len(card["summary"]) == 120
    assert card["info"] == "i" * 600
    assert card["series"]["1m"]["label"] == "a�b�"
    assert card["series"]["5m"]["value"] == 0, "zero is a value, not unknown"
    assert card["widgets"] == [
        {"type": "stat", "series": "1m"},
        {"type": "stat", "series": "5m"},
    ]


def card_with(**changes: Any) -> dict[str, Any]:
    return {"id": "c", "series": {"a": {"value": 1}}, **changes}


@pytest.mark.parametrize(
    ("printed", "kind", "where", "problem"),
    [
        (b"", "invalid_json", None, "no output"),
        (b"\xff", "invalid_json", "byte 0", "not UTF-8"),
        (b'{"schema": 1,', "invalid_json", "line 1 column 14", "Expecting"),
        (b'{"schema": 1} trailing', "invalid_json", "line 1 column 15", "Extra data"),
        (
            b'{"schema": 1, "cards": [{"id": "c", "series": {"a": {"value": NaN}}}]}',
            "invalid_json",
            None,
            "NaN is not valid JSON",
        ),
        (b"[]", "invalid_output", "(top)", "must be a JSON object"),
        (b'{"cards": []}', "invalid_output", "schema", "schema must be 1"),
        (b'{"schema": 1}', "invalid_output", "cards", "non-empty"),
        (b'{"schema": 1, "cards": []}', "invalid_output", "cards", "non-empty"),
        (
            output(*[card_with(id=f"c{i}") for i in range(9)]),
            "invalid_output",
            "cards",
            "at most 8 cards",
        ),
        (output(card_with(id="Bad")), "invalid_output", "cards[0].id", "id must match"),
        (
            output(card_with(), card_with()),
            "invalid_output",
            "cards[1].id",
            "two cards",
        ),
        (
            output(card_with(level="crit")),
            "invalid_output",
            "cards[0].level",
            "level must be ok, warning or critical",
        ),
        (output(card_with(wide=1)), "invalid_output", "cards[0].wide", "wide must be"),
        (
            output(card_with(title=5)),
            "invalid_output",
            "cards[0].title",
            "must be a string",
        ),
        (
            output(card_with(info=5)),
            "invalid_output",
            "cards[0].info",
            "info must be a string",
        ),
        (
            output(card_with(series=[])),
            "invalid_output",
            "cards[0].series",
            "must be an object",
        ),
        (
            output(card_with(series={f"s{i}": {"value": 1} for i in range(17)})),
            "invalid_output",
            "cards[0].series",
            "at most 16 series",
        ),
        (
            output(card_with(series={"-x": {"value": 1}})),
            "invalid_output",
            "cards[0].series.-x",
            "series name must match",
        ),
        (
            output(card_with(series={"a": 1})),
            "invalid_output",
            "cards[0].series.a",
            "a series must be an object",
        ),
        (
            output(card_with(series={"a": {}})),
            "invalid_output",
            "cards[0].series.a.value",
            "value is required",
        ),
        (
            output(card_with(series={"a": {"value": "12"}})),
            "invalid_output",
            "cards[0].series.a.value",
            "value must be a number or null",
        ),
        (
            output(card_with(series={"a": {"value": True}})),
            "invalid_output",
            "cards[0].series.a.value",
            "value must be a number or null",
        ),
        (
            output(card_with(series={"a": {"value": 10**16}})),
            "invalid_output",
            "cards[0].series.a.value",
            "within ±1e15",
        ),
        (
            b'{"schema":1,"cards":[{"id":"c","series":{"a":{"value":1e999}}}]}',
            "invalid_output",
            "cards[0].series.a.value",
            "finite",
        ),
        (
            output(card_with(widgets={})),
            "invalid_output",
            "cards[0].widgets",
            "widgets must be",
        ),
        (
            output(card_with(widgets=[{"type": "pie"}])),
            "invalid_output",
            "cards[0].widgets[0].type",
            "type must be stat",
        ),
        (
            output(card_with(widgets=[{"type": "stat", "series": "b"}])),
            "invalid_output",
            "cards[0].widgets[0].series",
            "no series 'b'",
        ),
        (
            output(card_with(widgets=[{"type": "meter", "series": "a", "max": 0}])),
            "invalid_output",
            "cards[0].widgets[0].max",
            "above 0",
        ),
        (
            output(card_with(widgets=[{"type": "chart", "series": []}])),
            "invalid_output",
            "cards[0].widgets[0].series",
            "1-8 series",
        ),
        (
            output(card_with(widgets=[{"type": "chart", "series": ["a", "a"]}])),
            "invalid_output",
            "cards[0].widgets[0].series",
            "appears twice",
        ),
        (
            output(
                card_with(
                    widgets=[{"type": "chart", "series": ["a"], "min": 5, "max": 1}]
                )
            ),
            "invalid_output",
            "cards[0].widgets[0].max",
            "above min",
        ),
        (
            output(card_with(widgets=[{"type": "rows", "rows": [{"level": "bad"}]}])),
            "invalid_output",
            "cards[0].widgets[0].rows[0].level",
            "level must be",
        ),
        (b'{"schema": 1, "error": 5}', "invalid_output", "error", "must be a string"),
    ],
)
def test_parse_output_rejects(
    printed: bytes, kind: str, where: str | None, problem: str
) -> None:
    from horatio import plugincards

    with pytest.raises(plugincards.Invalid) as caught:
        plugincards.parse_output(printed, "T")
    assert caught.value.kind == kind
    assert caught.value.where == where
    assert problem in caught.value.problem


def test_parse_output_too_deep(monkeypatch: pytest.MonkeyPatch) -> None:
    """How deep the parser goes depends on the Python build; past it, the run
    fails as invalid JSON instead of escaping as an exception."""
    from horatio import plugincards

    def deep(*args: Any, **kwargs: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr(plugincards.json, "loads", deep)
    with pytest.raises(plugincards.Invalid) as caught:
        plugincards.parse_output(b"[[[]]]", "T")
    assert (caught.value.kind, caught.value.problem) == (
        "invalid_json",
        "nested too deeply",
    )


def raw(stdout: bytes = b"", code: int | None = 0, stderr: bytes = b"") -> Any:
    from horatio import plugincards

    return plugincards.RawRun(
        None, None, code, stdout, len(stdout), stderr, len(stderr)
    )


def test_judge_failure_report_names_the_broken_rule() -> None:
    from horatio import plugincards

    printed = output(card_with(id="queue", level="crit"))
    got: Any = plugincards.judge(
        entry(), raw(printed, stderr=b"note\n"), ["nas.sh", "-v"]
    )
    assert got.cards is None
    assert got.detail == (
        'cards[0].level: level must be ok, warning or critical, got "crit"'
    )
    assert got.failure == {
        "kind": "invalid_output",
        "where": "cards[0].level",
        "problem": "level must be ok, warning or critical",
        "got": '"crit"',
        "argv": ["nas.sh", "-v"],
        "exit_code": 0,
        "stdout": printed.decode(),
        "stdout_bytes": len(printed),
        "stdout_truncated": False,
        "stderr": "note\n",
        "stderr_truncated": False,
        "contract": plugincards.CONTRACT_URL,
    }


def test_judge_exit_codes_and_script_errors() -> None:
    from horatio import plugincards

    script_error = b'{"schema": 1, "error": "token rejected"}'
    for code in (0, 2):
        got: Any = plugincards.judge(entry(), raw(script_error, code), [])
        assert (got.detail, got.failure["kind"]) == ("token rejected", "script_error")
    got: Any = plugincards.judge(entry(), raw(b"Traceback ...", 1, b"boom"), [])
    assert (got.detail, got.failure["kind"]) == ("exit 1", "exit_status")
    assert got.failure["stderr"] == "boom"
    got: Any = plugincards.judge(entry(), raw(output(card_with()), -9), [])
    assert (got.detail, got.failure["kind"]) == ("killed by signal 9", "exit_status")
    assert plugincards.judge(entry(), raw(output(card_with())), []).cards


def test_judge_truncates_the_excerpts() -> None:
    from horatio import plugincards

    big = b"x\x01" * 5000
    got: Any = plugincards.judge(entry(), raw(big, 0, b"e" * 3000), [])
    report: Any = got.failure
    assert len(report["stdout"]) == plugincards.STDOUT_EXCERPT
    assert "\x01" not in report["stdout"]
    assert report["stdout_bytes"] == len(big)
    assert report["stdout_truncated"] is True
    assert report["stderr_truncated"] is True


def test_script_text_reaching_a_report_or_the_log_is_cleaned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Terminal escapes (C0 and C1) and bidi overrides never reach the detail,
    the report, /text or the log, whichever field carried them."""
    from horatio import plugincards

    unsafe = "\x1b\x07\x9b\x7f\u202e\u2066"
    printed = output(card_with(series={"\x1b]0;x\x07\x1b[2J": {"value": 1}}))
    got: Any = plugincards.judge(
        entry(), raw(printed, stderr=b"a\x1b[2J\n\xc2\x9bb"), []
    )
    report: Any = got.failure
    for text in (got.detail, report["where"], report["got"], report["stderr"]):
        assert not set(unsafe) & set(text), text
    assert report["where"] == "cards[0].series.�]0;x��[2J"
    assert report["stderr"] == "a�[2J\n�b", "line breaks stay in the excerpt"
    plugincards._log_outcome(plugincards.EntryState(entry()), got)
    (line,) = [
        r.getMessage() for r in caplog.records if "Plugin card" in r.getMessage()
    ]
    assert "(stderr: a�[2J �b)" in line, "stderr is logged on one line"

    (card,) = plugincards.parse_output(
        output(
            card_with(
                title="T\x9b2J\u202eevil",
                summary="s\u2066\u2069\x85",
                info="help" + unsafe,
            )
        ),
        "Entry",
    )
    assert (card["title"], card["summary"]) == ("T�2J�evil", "s���")
    assert card["info"] == "help" + "�" * len(unsafe)


# ============================================================================
# Running a script
# ============================================================================


def run(argv: list[str], cwd: Path, timeout: float = 5, body: bytes = b"{}") -> Any:
    from horatio import plugincards

    return asyncio.run(plugincards.run_script(argv, body, cwd, timeout))


def test_run_script_happy_path_gets_stdin_and_argv(tmp_path: Path) -> None:
    script = write_script(
        tmp_path,
        "echo.py",
        "import json, os, sys\n"
        "print(json.dumps({'stdin': json.load(sys.stdin), 'argv': sys.argv[1:],"
        " 'cwd': os.getcwd()}))\n",
    )
    got = run(
        [sys.executable, "-I", str(script), "a b", ";", "$HOME"],
        tmp_path,
        body=b'{"x": 1}',
    )
    assert (got.kind, got.exit_code) == (None, 0)
    assert json.loads(got.stdout) == {
        "stdin": {"x": 1},
        "argv": ["a b", ";", "$HOME"],
        "cwd": str(tmp_path.resolve()),
    }


def test_run_script_exit_status_and_stderr(tmp_path: Path) -> None:
    script = write_script(tmp_path, "fail.sh", "#!/bin/sh\necho oops >&2\nexit 3\n")
    got = run([str(script)], tmp_path)
    assert (got.kind, got.exit_code, got.stderr) == (None, 3, b"oops\n")


def test_run_script_ignoring_stdin(tmp_path: Path) -> None:
    script = write_script(tmp_path, "quiet.sh", "#!/bin/sh\necho done\n")
    got = run([str(script)], tmp_path, body=b"x" * 1_000_000)
    assert (got.kind, got.exit_code, got.stdout) == (None, 0, b"done\n")


def test_run_script_caps_output(tmp_path: Path) -> None:
    script = write_script(
        tmp_path, "flood.py", "import sys\nsys.stdout.write('x' * (1 << 20))\n"
    )
    started = time.monotonic()
    got = run([sys.executable, "-I", str(script)], tmp_path)
    assert got.kind == "output_too_large"
    assert len(got.stdout) == 64 * 1024
    assert time.monotonic() - started < 4


def test_run_script_stops_reading_a_stderr_flood(tmp_path: Path) -> None:
    """Past the excerpt and a little more, the stderr pipe is paused: the
    script blocks on it instead of the server reading at full speed until the
    timeout. Some noise before the output still works."""
    flood = write_script(tmp_path, "flood.sh", "#!/bin/sh\nexec yes x >&2\n")
    cpu = time.process_time()
    got = run([str(flood)], tmp_path, timeout=1)
    assert got.kind == "timeout"
    assert len(got.stderr) == 2048
    assert time.process_time() - cpu < 0.5
    # Stay below the 64 KiB read budget. A larger write only completed when
    # spare kernel pipe capacity held the remainder after reads were paused.
    noisy = write_script(
        tmp_path,
        "noisy.py",
        "import sys\nsys.stderr.write('e' * 32_768)\nsys.stderr.flush()\nprint('{}')\n",
    )
    got = run([sys.executable, "-I", str(noisy)], tmp_path)
    assert (got.kind, got.exit_code, got.stdout) == (None, 0, b"{}\n")
    assert got.stderr_bytes > 2048


def test_run_script_timeout_kills_the_process_group(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    script = write_script(
        tmp_path, "hang.sh", f"#!/bin/sh\nsleep 30 &\necho $$ $! > {pids}\nsleep 30\n"
    )
    started = time.monotonic()
    got = run([str(script)], tmp_path, timeout=0.3)
    assert got.kind == "timeout"
    assert got.exit_code is None
    assert time.monotonic() - started < 3
    deadline = time.monotonic() + 2
    leader, child = (int(p) for p in pids.read_text().split())
    while (alive(leader) or alive(child)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(leader) and not alive(child)


def test_run_script_background_child_holding_stdout(tmp_path: Path) -> None:
    script = write_script(
        tmp_path, "bg.sh", "#!/bin/sh\necho '{}'\nsleep 30 &\nexit 0\n"
    )
    started = time.monotonic()
    got = run([str(script)], tmp_path)
    assert (got.kind, got.exit_code, got.stdout) == (None, 0, b"{}\n")
    assert time.monotonic() - started < 3


def test_run_script_spawn_failures(tmp_path: Path) -> None:
    assert run([str(tmp_path / "missing")], tmp_path).kind == "not_found"
    plain = write_script(tmp_path, "plain.sh", "#!/bin/sh\n", mode=0o644)
    assert run([str(plain)], tmp_path).kind == "not_executable"
    noshebang = write_script(tmp_path, "nosheb", "echo hi\n")
    got = run([str(noshebang)], tmp_path)
    assert got.kind in ("spawn_failed", None), "sh may run it itself"


def test_run_script_cancellation_propagates(tmp_path: Path) -> None:
    from horatio import plugincards

    pids = tmp_path / "pid"
    script = write_script(
        tmp_path, "slow.sh", f"#!/bin/sh\necho $$ > {pids}\nsleep 30\n"
    )

    async def main() -> None:
        task = asyncio.ensure_future(
            plugincards.run_script([str(script)], b"", tmp_path, 20)
        )
        while not pids.exists() or not pids.read_text().strip():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 10))
    pid = int(pids.read_text())
    deadline = time.monotonic() + 2
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(pid)


def test_execute_prechecks_and_python_plugins(tmp_path: Path) -> None:
    from horatio import plugincards

    missing: Any = asyncio.run(plugincards.execute(entry(plugin="none.sh"), tmp_path))
    assert missing.failure["kind"] == "not_found"
    assert missing.detail == "not found: plugins/none.sh"
    write_script(tmp_path, "nox.sh", "#!/bin/sh\n", mode=0o644)
    nox: Any = asyncio.run(plugincards.execute(entry(plugin="nox.sh"), tmp_path))
    assert nox.failure["kind"] == "not_executable"
    write_script(
        tmp_path,
        "card.py",
        "import json, sys\nreq = json.load(sys.stdin)\n"
        "print(json.dumps({'schema': 1, 'cards': [{'id': 'c', 'summary': req['id'] + "
        "req['options']['word'] + sys.argv[1]}]}))\n",
        mode=0o644,
    )
    got = asyncio.run(
        plugincards.execute(
            entry(plugin="card.py", args=["!"], options={"word": " hi"}), tmp_path
        )
    )
    assert got.cards is not None
    assert got.cards[0]["summary"] == "nas hi!"


# ============================================================================
# State and views
# ============================================================================


def good(*cards: dict[str, Any]) -> Any:
    from horatio import plugincards

    return plugincards.Outcome(
        plugincards.parse_output(output(*cards), "NAS"), None, None
    )


def bad(detail: str = "timeout") -> Any:
    from horatio import plugincards

    return plugincards.Outcome(None, detail, {"kind": "timeout"})


def chart_card(value: float, level: str = "ok", cid: str = "q") -> dict[str, Any]:
    return {
        "id": cid,
        "level": level,
        "summary": f"at {value}",
        "series": {"rx": {"value": value, "unit": "MB/s"}, "n": {"value": 1}},
        "widgets": [
            {"type": "chart", "series": ["rx"]},
            {"type": "stat", "series": "n"},
        ],
    }


def state(**changes: Any) -> Any:
    from horatio import plugincards

    return plugincards.EntryState(entry(**changes))


def test_snapshot_placeholder_then_cards_then_error() -> None:
    from horatio import plugincards

    st = state(title="NAS", history=True)
    states = {"nas": st}
    snap = plugincards.snapshot(100.0, states)
    assert snap["entries"]["nas"]["status"] == "pending"
    assert [(c["id"], c["status"], c["title"]) for c in snap["cards"]] == [
        ("nas", "pending", "NAS")
    ]
    plugincards.apply_outcome(st, good(chart_card(3.0, "warning")), 10.0, 40)
    snap = plugincards.snapshot(100.0, states)
    (card,) = snap["cards"]
    assert card["id"] == "nas.q"
    assert (card["status"], card["level"], card["level_since"], card["ts"]) == (
        "ok",
        "warning",
        10.0,
        10.0,
    )
    assert card["points"] == {"t": [10.0], "series": {"rx": [3.0]}}
    assert snap["entries"]["nas"] == {
        "status": "ok",
        "detail": None,
        "ts": 10.0,
        "duration_ms": 40,
        "failure": None,
    }
    plugincards.apply_outcome(st, bad(), 20.0, 5)
    snap = plugincards.snapshot(100.0, states)
    (card,) = snap["cards"]
    assert (card["id"], card["status"], card["detail"], card["level"]) == (
        "nas.q",
        "error",
        "timeout",
        None,
    )
    assert card["series"] == {} and card["points"] is None, "old values are never shown"
    assert snap["entries"]["nas"]["failure"] == {"kind": "timeout"}
    json.dumps(snap, allow_nan=False)


def test_error_before_any_good_run_is_the_placeholder() -> None:
    from horatio import plugincards

    st = state()
    plugincards.apply_outcome(st, bad("not found"), 1.0, 1)
    (card,) = plugincards.snapshot(2.0, {"nas": st})["cards"]
    assert (card["id"], card["status"], card["detail"]) == ("nas", "error", "not found")


def test_card_set_changes_and_level_since() -> None:
    from horatio import plugincards

    st = state()
    plugincards.apply_outcome(st, good(chart_card(1), chart_card(2, cid="r")), 1.0, 1)
    plugincards.apply_outcome(st, good(chart_card(1, "critical")), 2.0, 1)
    assert list(st.cards) == ["nas.q"]
    assert "nas.r" not in st.points and "nas.r" not in st.level_since
    assert st.level_since["nas.q"] == 2.0
    plugincards.apply_outcome(st, good(chart_card(5, "critical")), 3.0, 1)
    assert st.level_since["nas.q"] == 2.0, "unchanged level keeps its since"


@pytest.mark.parametrize(
    "configured", [{}, {"info": None}, {"info": ""}, {"info": "Configured help"}]
)
def test_config_info_overrides_every_card_and_the_placeholder(
    configured: dict[str, Any],
) -> None:
    from horatio import plugincards

    st = state(**configured)
    states = {"nas": st}
    override = configured.get("info")
    assert plugincards.snapshot(0, states)["cards"][0]["info"] == override
    plugincards.apply_outcome(st, bad(), 1, 1)
    assert plugincards.snapshot(1, states)["cards"][0]["info"] == override
    plugincards.apply_outcome(
        st,
        good({"id": "a", "info": "Script help"}, {"id": "b", "info": "Other help"}),
        10,
        1,
    )
    expected = (
        [override, override] if override is not None else ["Script help", "Other help"]
    )
    assert [c["info"] for c in plugincards.snapshot(10, states)["cards"]] == expected
    plugincards.apply_outcome(st, bad(), 20, 1)
    assert [c["info"] for c in plugincards.snapshot(20, states)["cards"]] == expected


def test_snapshot_info_updates_and_survives_failed_runs() -> None:
    from horatio import plugincards

    st = state()
    states = {"nas": st}
    assert plugincards.snapshot(0, states)["cards"][0]["info"] is None
    plugincards.apply_outcome(
        st, good({**chart_card(1), "info": "Jobs waiting for a worker."}), 10, 1
    )
    assert (
        plugincards.snapshot(10, states)["cards"][0]["info"]
        == "Jobs waiting for a worker."
    )
    plugincards.apply_outcome(st, bad(), 20, 1)
    failed = plugincards.snapshot(20, states)["cards"][0]
    assert (
        failed["status"] == "error" and failed["info"] == "Jobs waiting for a worker."
    )
    plugincards.apply_outcome(
        st, good({**chart_card(2), "info": "Updated help"}), 30, 1
    )
    assert plugincards.snapshot(30, states)["cards"][0]["info"] == "Updated help"
    for ts, fields in enumerate(({}, {"info": None}, {"info": ""}), 40):
        plugincards.apply_outcome(st, good({**chart_card(3), **fields}), ts, 1)
        assert not plugincards.snapshot(ts, states)["cards"][0]["info"]


def test_chart_window_cap_and_one_break_per_outage() -> None:
    from horatio import plugincards

    st = state()
    for i in range(plugincards.POINTS + 10):
        plugincards.apply_outcome(st, good(chart_card(i)), float(i), 1)
    window = st.points["nas.q"]
    assert len(window) == plugincards.POINTS
    for t in (1000.0, 1001.0, 1002.0):
        plugincards.apply_outcome(st, bad(), t, 1)
    plugincards.apply_outcome(st, good(chart_card(7)), 1003.0, 1)
    points = plugincards._points(st, "nas.q", st.cards["nas.q"])
    assert points["t"][-2:] == [1000.0, 1003.0]
    assert points["series"]["rx"][-2:] == [None, 7]


def test_live_units_restart_only_the_affected_series() -> None:
    from horatio import plugincards

    st = state(history=True)

    def reading(unit: str, value: float) -> Any:
        return good(
            {
                "id": "q",
                "series": {"t": {"value": value, "unit": unit}, "steady": {"value": 5}},
                "widgets": [{"type": "chart", "series": ["t", "steady"]}],
            }
        )

    plugincards.apply_outcome(st, reading("MB", 1000), 1000.0, 1)
    block, marks = plugincards.history_block({"nas": st})
    stored: Any = block
    plugincards.mark_recorded(marks, {"nas": st})
    plugincards.apply_outcome(st, reading("GB", 1), 1060.0, 1)
    card = plugincards.snapshot(1060, {"nas": st})["cards"][0]
    assert card["points"] == {
        "t": [1000.0, 1060.0],
        "series": {"t": [None, 1], "steady": [5, 5]},
    }
    assert stored["cards"]["nas.q"]["series"]["t"] == {
        "value": 1000,
        "label": "t",
        "unit": "MB",
    }
    fresh: Any = plugincards.history_block({"nas": st})[0]
    assert fresh["cards"]["nas.q"]["series"]["t"]["unit"] == "GB"


@pytest.mark.parametrize("bound", [10**400, -(10**400)])
def test_oversized_chart_bound_is_a_failed_run(bound: int) -> None:
    from horatio import plugincards

    printed = output(
        {
            "id": "q",
            "series": {"v": {"value": 1}},
            "widgets": [{"type": "chart", "series": ["v"], "max": bound}],
        }
    )
    result: Any = plugincards.judge(
        entry(),
        plugincards.RawRun(None, None, 0, printed, len(printed), b"", 0),
        ["nas.sh"],
    )
    assert result.cards is None
    assert result.failure["kind"] == "invalid_output"
    assert result.failure["where"] == "cards[0].widgets[0].max"


def test_unexpected_processing_failure_marks_old_values_unavailable_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from horatio import plugincards

    st = state(history=True)
    plugincards.apply_outcome(st, good(chart_card(1, "warning")), 1.0, 1)
    attempts = 0

    async def execute(*args: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("unexpected processing failure")
        return good(chart_card(2))

    async def sleep(delay: float) -> None:
        snap = plugincards.snapshot(10, {"nas": st})
        alarms: Any = plugincards.alarm_rows({"nas": st})
        block: Any = plugincards.history_block({"nas": st})[0]
        if attempts == 1:
            assert snap["entries"]["nas"]["failure"]["kind"] == "internal_error"
            assert snap["cards"][0]["series"] == {}
            assert alarms["active"] == [] and len(alarms["last_known"]) == 1
            assert block["cards"]["nas.q"]["status"] == "error"
        else:
            assert snap["cards"][0]["status"] == "ok"
            assert snap["cards"][0]["points"]["series"]["rx"] == [1, None, 2]
            assert alarms["last_known"] == []
            raise asyncio.CancelledError()

    monkeypatch.setattr(plugincards, "execute", execute)
    monkeypatch.setattr(plugincards.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(plugincards._entry_loop(st, tmp_path))
    assert attempts == 2


def test_stalled_runner_reads_as_an_error() -> None:
    from horatio import plugincards

    st = state()
    plugincards.apply_outcome(st, good(chart_card(1)), 1.0, 1)
    st.deadline = 50.0
    assert plugincards.current(st, 49.0)[0] == "ok"
    status, detail, failure = plugincards.current(st, 51.0)
    assert failure is not None
    assert (status, detail, failure["kind"]) == (
        "error",
        "runner stalled",
        "runner_stalled",
    )
    (card,) = plugincards.snapshot(60.0, {"nas": st}, mono=51.0)["cards"]
    assert card["status"] == "error"


def test_alarm_rows_active_last_known_and_source() -> None:
    from horatio import plugincards

    st = state()
    other = plugincards.EntryState(
        plugincards.read_plugin_entries(
            {"plugin_cards": [{"id": "ups", "plugin": "u.sh"}]}
        )[0]
    )
    states = {"nas": st, "ups": other}
    pending: Any = plugincards.alarm_rows(states)
    assert pending["source"]["status"] == "pending"
    plugincards.apply_outcome(
        st, good(chart_card(1, "warning"), chart_card(1, cid="r")), 5.0, 1
    )
    rows: Any = plugincards.alarm_rows(states)
    assert rows["active"] == [
        {
            "source": "plugin_cards",
            "key": "card/nas.q",
            "text": "NAS: at 1",
            "severity": "warning",
            "value": None,
            "since": 5.0,
            "initial": True,
        }
    ]
    assert rows["last_known"] == []
    assert rows["source"] == {"status": "ok", "ts": 5.0, "cards": 2, "partial": True}
    plugincards.apply_outcome(
        st, good(chart_card(1, "ok"), chart_card(1, "critical", "r")), 6.0, 1
    )
    again: Any = plugincards.alarm_rows(states)
    (row,) = again["active"]
    assert (row["key"], row["severity"], row["initial"]) == (
        "card/nas.r",
        "critical",
        False,
    )
    plugincards.apply_outcome(st, bad(), 7.0, 1)
    rows: Any = plugincards.alarm_rows(states)
    assert rows["active"] == []
    assert [(r["key"], r["last_observed"]) for r in rows["last_known"]] == [
        ("card/nas.r", 6.0)
    ]
    assert rows["source"]["status"] == "error"
    # Named so the Alarms card can say which check is failing; "ups" is only pending.
    assert rows["source"]["failing"] == ["nas"]


def test_history_block_three_cases_and_mark_recorded() -> None:
    from horatio import plugincards

    st = state(history=True)
    quiet = plugincards.EntryState(
        plugincards.read_plugin_entries(
            {"plugin_cards": [{"id": "off", "plugin": "o.sh"}]}
        )[0]
    )
    states = {"nas": st, "off": quiet}
    assert plugincards.history_block(states) == (None, {}), "pending: nothing"
    plugincards.apply_outcome(st, good(chart_card(1 / 3, "warning")), 5.0, 1)
    plugincards.apply_outcome(quiet, good(chart_card(1)), 5.0, 1)
    block, marks = plugincards.history_block(states)
    assert block == {
        "schema": 1,
        "cards": {
            "nas.q": {
                "title": "NAS",
                "plugin": "nas.sh",
                "observed_at": 5.0,
                "level": "warning",
                "series": {
                    "rx": {"value": 0.333333, "label": "rx", "unit": "MB/s"},
                    "n": {"value": 1, "label": "n", "unit": ""},
                },
            }
        },
    }
    assert marks == {"nas": 1}
    assert plugincards.history_block(states)[0] is not None, "not consumed until saved"
    plugincards.mark_recorded(marks, states)
    assert plugincards.history_block(states) == (None, {}), "no new reading: absent"
    plugincards.apply_outcome(st, bad("exit 2"), 6.0, 1)
    block, marks = plugincards.history_block(states)
    assert block == {
        "schema": 1,
        "cards": {
            "nas.q": {
                "title": "NAS",
                "plugin": "nas.sh",
                "status": "error",
                "detail": "exit 2",
            }
        },
    }
    assert marks == {}


def test_route_serves_the_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from fastapi import FastAPI

    from horatio import plugincards

    st = state()
    plugincards.apply_outcome(st, good(chart_card(2)), 1.0, 1)
    monkeypatch.setattr(plugincards, "STATES", {"nas": st})
    app = FastAPI()
    app.include_router(plugincards.router)

    async def get() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://t"
        ) as client:
            return await client.get("/api/plugin-cards")

    response = asyncio.run(get())
    assert response.status_code == 200
    body = response.json()
    assert body["schema"] == 1
    assert [c["id"] for c in body["cards"]] == ["nas.q"]


# ============================================================================
# Shipped examples
# ============================================================================


EXAMPLES = Path(__file__).resolve().parents[2] / "plugins" / "examples"


def test_shipped_shell_examples_are_executable() -> None:
    scripts = list(EXAMPLES.glob("*.sh"))
    assert scripts
    for script in scripts:
        assert script.stat().st_mode & stat.S_IXUSR, f"{script.name} needs chmod +x"


def test_load_example_prints_a_valid_card(app_dir: Path) -> None:
    from horatio import plugincards

    script = app_dir / "plugins" / "examples" / "load.sh"
    assert script.is_file(), "the disposable application must include shipped examples"
    for args, level in (([], "ok"), (["0"], "warning")):
        got = asyncio.run(
            plugincards.execute(
                entry(plugin="examples/load.sh", args=args), app_dir / "plugins"
            )
        )
        assert got.cards is not None, got.detail
        assert got.cards[0]["level"] == level
        assert set(got.cards[0]["series"]) == {"1m", "5m", "15m"}


class _Handler(BaseHTTPRequestHandler):
    status = 200
    seen: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        type(self).seen.append(self.headers.get("Authorization", ""))
        body = json.dumps(
            {
                "queue": {"depth": 12},
                "disks": [{"used": 91.5}],
                "version": "2.4",
                "net": {"rx": 3.1, "tx": 0.4},
            }
        ).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


def run_http_json(
    folder: Path, options: dict[str, Any]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(EXAMPLES / "http-json.py")],
        input=json.dumps({"schema": 1, "id": "nas", "options": options}),
        capture_output=True,
        text=True,
        cwd=folder,
        timeout=20,
    )


def test_http_json_example_never_prints_the_token(tmp_path: Path) -> None:
    from horatio import plugincards

    token = "s3cret-token-value"
    (tmp_path / "nas.token").write_text(token + "\n")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    values = [
        {"key": "depth", "path": "queue.depth", "label": "Queue", "warning": 10},
        {
            "key": "disk",
            "path": "disks.0.used",
            "max": 100,
            "unit": "%",
            "critical": 90,
        },
        {"key": "rx", "path": "net.rx", "chart": "Net"},
        {"key": "tx", "path": "net.tx", "chart": "Net"},
        {"path": "version", "label": "Version"},
        {"key": "gone", "path": "no.such"},
    ]
    try:
        done = run_http_json(
            tmp_path,
            {
                "url": f"{base}/api?key={token}",
                "token_file": "nas.token",
                "values": values,
            },
        )
        assert _Handler.seen[-1] == f"Bearer {token}"
        assert token not in done.stdout + done.stderr
        (card,) = plugincards.parse_output(done.stdout.encode(), "NAS")
        assert card["level"] == "critical"
        assert "Queue 12 ≥ 10" in card["summary"]
        assert "disks.0.used 91.5 % ≥ 90" in card["summary"]
        assert card["series"]["gone"]["value"] is None
        assert [w["type"] for w in card["widgets"]] == [
            "stat",
            "stat",
            "meter",
            "chart",
            "rows",
        ]
        _Handler.status = 403
        done = run_http_json(
            tmp_path,
            {"url": f"{base}/x/{token}", "token_file": "nas.token", "values": values},
        )
        assert token not in done.stdout + done.stderr
        assert json.loads(done.stdout)["error"] == "127.0.0.1 answered HTTP 403"
    finally:
        _Handler.status = 200
        server.shutdown()
        server.server_close()
    done = run_http_json(
        tmp_path, {"url": f"{base}/{token}", "token_file": "nas.token"}
    )
    assert token not in done.stdout + done.stderr
    assert json.loads(done.stdout)["error"].startswith("cannot reach 127.0.0.1")


def test_http_json_example_series_keys_from_paths() -> None:
    """Keys made from paths start with a letter or digit, and paths that cut to
    the same 32 characters still get distinct keys; the card is valid."""
    import importlib.util

    from horatio import plugincards

    spec = importlib.util.spec_from_file_location(
        "http_json", EXAMPLES / "http-json.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    long = "averyveryverylongprefix_metrics"
    doc = {
        "_links": {"n": 1},
        "@count": 7,
        "@": 3,
        long: {"rx_per_s": 1, "tx_per_s": 2},
    }
    values = [
        {"path": "_links.n"},
        {"path": "@count"},
        {"path": "@"},
        {"path": ""},
        {"path": f"{long}.rx_per_s", "chart": "Net"},
        {"path": f"{long}.tx_per_s", "chart": "Net"},
    ]
    card = module.build({"values": values}, doc)
    (parsed,) = plugincards.parse_output(output(card), "T")
    keys = list(parsed["series"])
    assert keys == ["links.n", "count", "v", "v_2", f"{long}.", f"{long[:30]}_2"]
    assert all(len(k) <= 32 for k in keys)
    assert parsed["widgets"][-1]["series"] == keys[-2:]


@pytest.mark.parametrize("broken_step", ["apply_outcome", "_log_outcome"])
def test_internal_error_fallback_preserves_outage_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
    broken_step: str,
) -> None:
    from horatio import plugincards

    st = state(history=True)
    plugincards.apply_outcome(
        st, good(chart_card(1, "warning"), chart_card(3, cid="other")), 1000, 1
    )
    now = [1010.0]
    monkeypatch.setattr(
        plugincards,
        "time",
        SimpleNamespace(time=lambda: now[0], monotonic=lambda: now[0]),
    )

    def broken(*args: Any) -> None:
        raise RuntimeError("injected bookkeeping failure")

    with monkeypatch.context() as failure:
        failure.setattr(plugincards, broken_step, broken)
        for stamp in (1010.0, 1020.0):
            now[0] = stamp
            plugincards._record_internal_error(st, stamp - 0.5)
            assert (st.ts, st.duration_ms) == (stamp, 500)
            assert st.status == "error" and st.outage_marked
            assert st.failure["kind"] == "internal_error"
        snap = plugincards.snapshot(now[0], {"nas": st})
        assert all(card["series"] == {} for card in snap["cards"])
        alarms = plugincards.alarm_rows({"nas": st})
        assert alarms is not None
        assert alarms["active"] == []
        assert alarms["last_known"][0]["last_observed"] == 1000
        block, _ = plugincards.history_block({"nas": st})
        assert block is not None
        assert all(card["status"] == "error" for card in block["cards"].values())

    plugincards.apply_outcome(
        st, good(chart_card(2), chart_card(4, cid="other")), 1030, 1
    )
    cards = plugincards.snapshot(1030, {"nas": st})["cards"]
    assert st.status == "ok" and not st.outage_marked
    assert [card["points"]["t"] for card in cards] == [[1000, 1010, 1030]] * 2
    assert [card["points"]["series"]["rx"] for card in cards] == [
        [1, None, 2],
        [3, None, 4],
    ]
    recovered = plugincards.alarm_rows({"nas": st})
    assert recovered is not None and recovered["last_known"] == []


def test_internal_error_is_recorded_even_when_recording_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loop's own failure path must not raise: the card says what happened
    instead of the loop dying and reading as "runner stalled"."""
    from horatio import plugincards

    st = state()
    plugincards._record_internal_error(st, time.monotonic())
    first: Any = st.failure
    assert (st.status, first["kind"]) == ("error", "internal_error")

    def broken(*args: Any) -> None:
        raise RuntimeError("apply_outcome is broken")

    monkeypatch.setattr(plugincards, "apply_outcome", broken)
    again = state()
    plugincards._record_internal_error(again, time.monotonic())
    assert again.status == "error"
    assert again.detail == "plugin processing failed (see server log)"
    report: Any = plugincards.current(again)[2]
    assert report["kind"] == "internal_error"
