"""Plugin cards (config.json plugin_cards): scripts in plugins/ run on a schedule,
the cards they print, the live chart windows, the alarm rows and history block
built from them, and /api/plugin-cards. The contract is plugins/README.md.

May import: core.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from typing import Any, Final, NamedTuple, NoReturn, cast

from fastapi import APIRouter
from fastapi.responses import Response

from horatio import core

router: APIRouter = APIRouter()

PLUGINS_DIR: Final[Path] = core.ROOT_DIR / "plugins"
CONTRACT_URL: Final[str] = (
    "https://github.com/mivanit/horatio/blob/main/plugins/README.md#output"
)

ID_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
PLUGIN_RE: Final[re.Pattern[str]] = re.compile(
    r"(examples/)?[A-Za-z0-9_-]{1,64}(\.[A-Za-z0-9]{1,8})?"
)
SERIES_KEY_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")

LEVELS: Final[tuple[str, ...]] = ("ok", "warning", "critical")
WIDGET_TYPES: Final[tuple[str, ...]] = ("stat", "meter", "chart", "rows")

MAX_OUTPUT: Final[int] = 64 * 1024
MAX_CARDS: Final[int] = 8
MAX_SERIES: Final[int] = 16
MAX_WIDGETS: Final[int] = 16
MAX_CHART_SERIES: Final[int] = 8
MAX_ROWS: Final[int] = 32
MAX_VALUE: Final[float] = 1e15
# Trimmed silently, never a failure: a long string is still a valid card.
LIMITS: Final[dict[str, int]] = {
    "title": 60,
    "summary": 120,
    "info": 600,
    "label": 40,
    "unit": 12,
    "text": 120,
    "error": 200,
}
# Points kept per card for its live charts; one row per good run.
POINTS: Final[int] = 240
# What a failure report keeps of each stream.
STDOUT_EXCERPT: Final[int] = 4096
STDERR_EXCERPT: Final[int] = 2048
# Stderr read (and dropped) past the excerpt before the pipe is paused: a
# script that floods stderr then blocks on the full pipe instead of keeping
# the server reading at full speed, while some noise still costs nothing.
STDERR_READ: Final[int] = 64 * 1024
GOT_EXCERPT: Final[int] = 200
# Allowance past a run's sleep and timeout before the poller itself counts as stuck.
STALL_GRACE: Final[float] = 5.0
# After the script has exited, how long to wait for the rest of its output.
DRAIN_WAIT: Final[float] = 0.5
REAP_WAIT: Final[float] = 2.0


# ============================================================================
# Config
# ============================================================================


class PluginEntry(NamedTuple):
    """One plugin_cards entry: one script, run every ``interval`` seconds."""

    id: str
    plugin: str  # path under plugins/
    title: str
    interval: float
    timeout: float
    history: bool
    args: tuple[str, ...]
    options: dict[str, Any]
    info: str | None = None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def read_plugin_entries(cfg: dict[str, Any]) -> list[PluginEntry]:
    """The plugin_cards entries, in config order; absent or null means none.
    A wrong shape is fatal at start, like http_targets."""
    raw: Any = cfg.get("plugin_cards")
    if raw is None:
        return []

    def bad(why: str) -> NoReturn:
        sys.exit(
            f'{core.CONFIG_FILE}: plugin_cards must be a list of {{"id": "<name>", '
            f'"plugin": "<file in plugins/>"}} objects (plugins/README.md): {why}'
        )

    if not isinstance(raw, list):
        bad(f"got {json.dumps(raw)}")
    entries: list[PluginEntry] = []
    entry: Any
    for entry in raw:
        if not isinstance(entry, dict):
            bad(f"got entry {json.dumps(entry)}")
        eid: Any = entry.get("id")
        if not isinstance(eid, str) or not ID_RE.fullmatch(eid):
            bad(f"id must match {ID_RE.pattern}, got {json.dumps(eid)}")
        if any(e.id == eid for e in entries):
            bad(f"two entries have the id {eid!r}")
        plugin: Any = entry.get("plugin")
        if not isinstance(plugin, str) or not PLUGIN_RE.fullmatch(plugin):
            bad(
                f"{eid!r} plugin must be a file name in plugins/ "
                f"(or examples/<name>), got {json.dumps(plugin)}"
            )
        title: Any = entry.get("title", eid)
        if not isinstance(title, str) or not title.strip():
            bad(f"{eid!r} title must be a non-empty string, got {json.dumps(title)}")
        info: Any = entry.get("info")
        if info is not None and not isinstance(info, str):
            bad(f"{eid!r} info must be a string or null, got {json.dumps(info)}")
        interval: Any = entry.get("interval", 60)
        if not _is_number(interval) or not 10 <= interval <= 86400:
            bad(
                f"{eid!r} interval must be 10-86400 seconds, got {json.dumps(interval)}"
            )
        timeout: Any = entry.get("timeout", 10)
        if not _is_number(timeout) or not 1 <= timeout <= 60:
            bad(f"{eid!r} timeout must be 1-60 seconds, got {json.dumps(timeout)}")
        history: Any = entry.get("history", False)
        if not isinstance(history, bool):
            bad(f"{eid!r} history must be true or false, got {json.dumps(history)}")
        args: Any = entry.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            bad(f"{eid!r} args must be a list of strings, got {json.dumps(args)}")
        options: Any = entry.get("options", {})
        if not isinstance(options, dict):
            bad(f"{eid!r} options must be an object, got {json.dumps(options)}")
        entries.append(
            PluginEntry(
                eid,
                plugin,
                _clean(title)[: LIMITS["title"]],
                float(interval),
                float(timeout),
                history,
                tuple(args),
                options,
                _clean(info)[: LIMITS["info"]] if info is not None else None,
            )
        )
    return entries


def launch_argv(entry: PluginEntry, plugins_dir: Path) -> list[str]:
    """``*.py`` runs under this interpreter in isolated mode (no x bit needed,
    the venv's packages available); anything else is executed directly."""
    path: str = str(plugins_dir / entry.plugin)
    if entry.plugin.endswith(".py"):
        return [sys.executable, "-I", path, *entry.args]
    return [path, *entry.args]


# ============================================================================
# Running a script
# ============================================================================


class _Run(asyncio.SubprocessProtocol):
    """Collects stdout up to a cap and the head of stderr. ``stop`` resolves
    when the process exits or the output overflows; ``out_eof`` when stdout
    closes; ``exited`` when the process is reaped."""

    def __init__(self, loop: asyncio.AbstractEventLoop, max_out: int) -> None:
        self.max_out: int = max_out
        self.out: bytearray = bytearray()
        self.out_bytes: int = 0
        self.overflow: bool = False
        self.err: bytearray = bytearray()
        self.err_bytes: int = 0
        self.stop: asyncio.Future[None] = loop.create_future()
        self.out_eof: asyncio.Future[None] = loop.create_future()
        self.exited: asyncio.Future[None] = loop.create_future()
        self.transport: asyncio.SubprocessTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = cast("asyncio.SubprocessTransport", transport)

    @staticmethod
    def _resolve(fut: asyncio.Future[None]) -> None:
        if not fut.done():
            fut.set_result(None)

    def pipe_data_received(self, fd: int, data: bytes | str) -> None:
        chunk: bytes = data.encode() if isinstance(data, str) else data
        if fd == 1:
            self.out_bytes += len(chunk)
            room: int = self.max_out - len(self.out)
            if len(chunk) > room:
                self.out.extend(chunk[: max(0, room)])
                self.overflow = True
                self._resolve(self.stop)
            else:
                self.out.extend(chunk)
        elif fd == 2:
            self.err_bytes += len(chunk)
            room = STDERR_EXCERPT - len(self.err)
            if room > 0:
                self.err.extend(chunk[:room])
            if self.err_bytes > STDERR_READ and self.transport is not None:
                pipe: Any = self.transport.get_pipe_transport(2)
                pipe.pause_reading()

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if fd == 1:
            self._resolve(self.out_eof)

    def process_exited(self) -> None:
        self._resolve(self.exited)
        self._resolve(self.stop)


class RawRun(NamedTuple):
    """What a script did, before its output is read."""

    kind: str | None  # a failure found by the runner itself, else None
    detail: str | None
    exit_code: int | None  # None when it did not exit on its own
    stdout: bytes
    stdout_bytes: int
    stderr: bytes
    stderr_bytes: int


async def run_script(
    argv: list[str], body: bytes, cwd: Path, timeout: float, max_out: int = MAX_OUTPUT
) -> RawRun:
    """Run ``argv`` in its own session with ``body`` on stdin. Never waits on
    more than the timeout plus a short drain: a child holding stdout open or
    printing without end cannot hang it, and the whole process group is killed
    on the way out."""
    loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
    e: OSError
    try:
        transport, p = await loop.subprocess_exec(
            lambda: _Run(loop, max_out),
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError:
        return RawRun("not_found", "not found", None, b"", 0, b"", 0)
    except PermissionError:
        return RawRun("not_executable", "not executable", None, b"", 0, b"", 0)
    except OSError as e:
        why: str = e.strerror or type(e).__name__
        if e.errno == 8:  # ENOEXEC
            why = "exec format error (missing #! line?)"
        return RawRun("spawn_failed", f"cannot start: {why}", None, b"", 0, b"", 0)
    run: _Run = p
    pid: int = transport.get_pid()
    kind: str | None = None
    detail: str | None = None
    try:
        stdin: asyncio.WriteTransport | None = cast(
            "asyncio.WriteTransport | None", transport.get_pipe_transport(0)
        )
        try:
            if stdin is not None:
                stdin.write(body)
                stdin.write_eof()
        except (ConnectionError, OSError):
            pass  # a script may exit without reading its input
        await asyncio.wait({run.stop}, timeout=timeout)
        if run.overflow:
            kind, detail = "output_too_large", f"output over {max_out // 1024} KiB"
        elif not run.exited.done():
            kind, detail = "timeout", f"timeout after {timeout:g}s"
        else:
            await asyncio.wait({run.out_eof}, timeout=DRAIN_WAIT)
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)  # always: sweeps anything it left behind
        except (ProcessLookupError, PermissionError):
            pass
        try:
            if not run.exited.done():
                await asyncio.wait({run.exited}, timeout=REAP_WAIT)
        finally:
            transport.close()
    code: int | None = transport.get_returncode() if kind is None else None
    return RawRun(
        kind,
        detail,
        code,
        bytes(run.out),
        run.out_bytes,
        bytes(run.err),
        run.err_bytes,
    )


# ============================================================================
# Reading what a script printed
# ============================================================================


class Invalid(Exception):
    """A broken rule of the output contract: where, which rule, what was there."""

    def __init__(
        self, kind: str, where: str | None, problem: str, got: str | None = None
    ) -> None:
        super().__init__(problem)
        self.kind: str = kind
        self.where: str | None = where
        self.problem: str = problem
        self.got: str | None = got


class ScriptError(Exception):
    """The script reported its own failure with {"error": ...}."""


_MISSING: Final[object] = object()


def _got(value: Any) -> str | None:
    if value is _MISSING:
        return None
    text: str = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= GOT_EXCERPT else text[: GOT_EXCERPT - 1] + "…"


def _fail(where: str, problem: str, value: Any = _MISSING) -> NoReturn:
    raise Invalid("invalid_output", where, problem, _got(value))


def _unsafe(c: str) -> bool:
    """C0 and C1 controls (terminals act on both, as escape sequences), DEL,
    bidi overrides and isolates (they reorder the text around them), and lone
    surrogates."""
    n: int = ord(c)
    return (
        n < 32
        or 127 <= n <= 159
        or 0x202A <= n <= 0x202E
        or 0x2066 <= n <= 0x2069
        or 0xD800 <= n <= 0xDFFF
    )


def _clean(text: str) -> str:
    """Unsafe characters (see _unsafe) become U+FFFD."""
    return "".join("�" if _unsafe(c) else c for c in text)


def _text(obj: Mapping[Any, Any], key: str, where: str, limit: str) -> str | None:
    value: Any = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(f"{where}.{key}", f"{key} must be a string", value)
    return _clean(value)[: LIMITS[limit]]


def _value(value: Any, where: str) -> int | float | None:
    """A finite number within ±1e15, or null. Integers stay exact."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(where, "value must be a number or null", value)
    if isinstance(value, int):
        if abs(value) > MAX_VALUE:
            _fail(where, "value must be within ±1e15", value)
        return value
    if not math.isfinite(value) or abs(value) > MAX_VALUE:
        _fail(where, "value must be a finite number within ±1e15", value)
    return value


def _bound(widget: Mapping[Any, Any], key: str, where: str) -> float | None:
    value: Any = widget.get(key)
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or abs(value) > sys.float_info.max
        or not math.isfinite(value)
    ):
        _fail(f"{where}.{key}", f"{key} must be a finite number", value)
    return value


def _series_ref(value: Any, series: Mapping[str, Any], where: str) -> str:
    if not isinstance(value, str):
        _fail(where, "series must name one of the card's series", value)
    if value not in series:
        _fail(where, f"no series {value!r} on this card", value)
    return value


def _widget(raw: Any, series: Mapping[str, Any], where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        _fail(where, "a widget must be an object", raw)
    kind: Any = raw.get("type")
    if not isinstance(kind, str) or kind not in WIDGET_TYPES:
        _fail(f"{where}.type", "type must be stat, meter, chart or rows", kind)
    if kind == "stat":
        return {
            "type": "stat",
            "series": _series_ref(raw.get("series"), series, f"{where}.series"),
        }
    if kind == "meter":
        top: float | None = _bound(raw, "max", where)
        if top is not None and top <= 0:
            _fail(f"{where}.max", "max must be above 0", top)
        return {
            "type": "meter",
            "series": _series_ref(raw.get("series"), series, f"{where}.series"),
            "max": 100 if top is None else top,
        }
    if kind == "chart":
        keys: Any = raw.get("series")
        if not isinstance(keys, list) or not 1 <= len(keys) <= MAX_CHART_SERIES:
            _fail(
                f"{where}.series",
                f"series must be a list of 1-{MAX_CHART_SERIES} series names",
                keys,
            )
        refs: list[str] = [
            _series_ref(k, series, f"{where}.series[{i}]") for i, k in enumerate(keys)
        ]
        if len(set(refs)) != len(refs):
            _fail(f"{where}.series", "a series appears twice", keys)
        lo: float | None = _bound(raw, "min", where)
        hi: float | None = _bound(raw, "max", where)
        if lo is not None and hi is not None and lo >= hi:
            _fail(f"{where}.max", "max must be above min", hi)
        return {
            "type": "chart",
            "title": _text(raw, "title", where, "title"),
            "series": refs,
            "min": lo,
            "max": hi,
        }
    rows: Any = raw.get("rows")
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        _fail(f"{where}.rows", f"rows must be a list of at most {MAX_ROWS} rows", rows)
    out: list[dict[str, Any]] = []
    for i, row in enumerate(rows):
        at: str = f"{where}.rows[{i}]"
        if not isinstance(row, dict):
            _fail(at, "a row must be an object", row)
        level: Any = row.get("level")
        if level is not None and level not in LEVELS:
            _fail(f"{at}.level", "level must be ok, warning or critical", level)
        out.append(
            {
                "label": _text(row, "label", at, "label") or "",
                "text": _text(row, "text", at, "text") or "",
                "level": level,
            }
        )
    return {"type": "rows", "title": _text(raw, "title", where, "title"), "rows": out}


def _card(raw: Any, where: str, default_title: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        _fail(where, "a card must be an object", raw)
    cid: Any = raw.get("id")
    if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
        _fail(f"{where}.id", f"id must match {ID_RE.pattern}", cid)
    level: Any = raw.get("level", "ok")
    if level not in LEVELS:
        _fail(f"{where}.level", "level must be ok, warning or critical", level)
    wide: Any = raw.get("wide", False)
    if not isinstance(wide, bool):
        _fail(f"{where}.wide", "wide must be true or false", wide)
    raw_series: Any = raw.get("series", {})
    if not isinstance(raw_series, dict):
        _fail(f"{where}.series", "series must be an object of named series", raw_series)
    if len(raw_series) > MAX_SERIES:
        _fail(
            f"{where}.series", f"at most {MAX_SERIES} series per card", len(raw_series)
        )
    series: dict[str, dict[str, Any]] = {}
    key: Any
    for key, item in raw_series.items():
        at: str = f"{where}.series.{key}"
        if not SERIES_KEY_RE.fullmatch(key):
            _fail(at, f"series name must match {SERIES_KEY_RE.pattern}", key)
        if not isinstance(item, dict):
            _fail(at, 'a series must be an object like {"value": 1}', item)
        if "value" not in item:
            _fail(f"{at}.value", "value is required (a number or null)")
        series[key] = {
            "value": _value(item["value"], f"{at}.value"),
            "label": _text(item, "label", at, "label") or key,
            "unit": _text(item, "unit", at, "unit") or "",
        }
    raw_widgets: Any = raw.get("widgets")
    widgets: list[dict[str, Any]]
    if raw_widgets is None:
        widgets = [{"type": "stat", "series": k} for k in series]
    else:
        if not isinstance(raw_widgets, list) or len(raw_widgets) > MAX_WIDGETS:
            _fail(
                f"{where}.widgets",
                f"widgets must be a list of at most {MAX_WIDGETS} widgets",
                raw_widgets,
            )
        widgets = [
            _widget(w, series, f"{where}.widgets[{i}]")
            for i, w in enumerate(raw_widgets)
        ]
    return {
        "id": cid,
        "title": _text(raw, "title", where, "title") or default_title,
        "summary": _text(raw, "summary", where, "summary"),
        "info": _text(raw, "info", where, "info"),
        "level": level,
        "wide": wide,
        "series": series,
        "widgets": widgets,
    }


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not valid JSON")


def parse_output(stdout: bytes, default_title: str) -> list[dict[str, Any]]:
    """The cards a script printed, checked against the contract. Raises
    Invalid naming the first broken rule, or ScriptError for {"error": ...}."""
    text: str
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError as e:
        raise Invalid(
            "invalid_json", f"byte {e.start}", "output is not UTF-8"
        ) from None
    if not text.strip():
        raise Invalid("invalid_json", None, "no output (expected one JSON object)")
    doc: Any
    try:
        doc = json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError as e:
        raise Invalid(
            "invalid_json", f"line {e.lineno} column {e.colno}", e.msg
        ) from None
    except ValueError as e:
        raise Invalid("invalid_json", None, str(e)) from None
    except RecursionError:
        raise Invalid("invalid_json", None, "nested too deeply") from None
    if not isinstance(doc, dict):
        _fail("(top)", "output must be a JSON object", doc)
    if doc.get("schema") != 1:
        _fail("schema", "schema must be 1", doc.get("schema", _MISSING))
    if "error" in doc:
        err: Any = doc["error"]
        if not isinstance(err, str):
            _fail("error", "error must be a string", err)
        raise ScriptError(_clean(err)[: LIMITS["error"]] or "error")
    cards: Any = doc.get("cards")
    if not isinstance(cards, list) or not cards:
        _fail(
            "cards",
            'output needs a non-empty "cards" list, or "error"',
            doc.get("cards", _MISSING),
        )
    if len(cards) > MAX_CARDS:
        _fail("cards", f"at most {MAX_CARDS} cards per run", len(cards))
    out: list[dict[str, Any]] = []
    for i, raw in enumerate(cards):
        card: dict[str, Any] = _card(raw, f"cards[{i}]", default_title)
        if any(c["id"] == card["id"] for c in out):
            _fail(f"cards[{i}].id", "two cards have this id", card["id"])
        out.append(card)
    return out


def _excerpt(data: bytes, limit: int) -> str:
    """Like _clean, but keeps line breaks and tabs: it is shown as a block."""
    text: str = data[:limit].decode("utf-8", errors="replace")
    return "".join(c if c in "\n\t" or not _unsafe(c) else "�" for c in text)


class Outcome(NamedTuple):
    """One finished run: the cards, or the failure report."""

    cards: list[dict[str, Any]] | None
    detail: str | None
    failure: dict[str, Any] | None


def judge(entry: PluginEntry, raw: RawRun, argv_shown: list[str]) -> Outcome:
    """Turn what a script did into cards or a failure report. An {"error": ...}
    object is the detail whatever the exit code."""
    kind: str | None = raw.kind
    detail: str | None = raw.detail
    where: str | None = None
    problem: str | None = None
    got: str | None = None
    cards: list[dict[str, Any]] | None = None
    if kind is None:
        e: Invalid
        try:
            cards = parse_output(raw.stdout, entry.title)
        except ScriptError as err:
            kind, detail = "script_error", str(err)
        except Invalid as e:
            if raw.exit_code != 0:
                kind, detail = "exit_status", _exit_detail(raw.exit_code)
            else:
                # `where` holds the script's own keys (a series name), so it
                # is cleaned like any text the script printed.
                kind, problem = e.kind, _clean(e.problem)
                where = e.where and _clean(e.where)
                got = e.got and _clean(e.got)
                detail = (f"{where}: " if where else "") + problem
                if got is not None:
                    detail += f", got {got}"
        else:
            if raw.exit_code != 0:
                cards = None
                kind, detail = "exit_status", _exit_detail(raw.exit_code)
    if kind is None and cards is not None:
        return Outcome(cards, None, None)
    return Outcome(
        None,
        detail,
        {
            "kind": kind,
            "where": where,
            "problem": problem,
            "got": got,
            "argv": argv_shown,
            "exit_code": raw.exit_code,
            "stdout": _excerpt(raw.stdout, STDOUT_EXCERPT),
            "stdout_bytes": raw.stdout_bytes,
            "stdout_truncated": raw.stdout_bytes > STDOUT_EXCERPT,
            "stderr": _excerpt(raw.stderr, STDERR_EXCERPT),
            "stderr_truncated": raw.stderr_bytes > STDERR_EXCERPT,
            "contract": CONTRACT_URL,
        },
    )


def _exit_detail(code: int | None) -> str:
    if code is not None and code < 0:
        return f"killed by signal {-code}"
    return f"exit {code}"


def _precheck(entry: PluginEntry, plugins_dir: Path) -> RawRun | None:
    """A missing or non-executable file fails here with a clear word, before a
    spawn that would report the interpreter's view of it."""
    path: Path = plugins_dir / entry.plugin
    if not path.is_file():
        return RawRun(
            "not_found", f"not found: plugins/{entry.plugin}", None, b"", 0, b"", 0
        )
    if not entry.plugin.endswith(".py") and not os.access(path, os.X_OK):
        return RawRun(
            "not_executable",
            f"not executable: plugins/{entry.plugin} (chmod +x, and a #! line)",
            None,
            b"",
            0,
            b"",
            0,
        )
    return None


async def execute(entry: PluginEntry, plugins_dir: Path = PLUGINS_DIR) -> Outcome:
    """Run an entry's script once and judge what it printed."""
    shown: list[str] = [entry.plugin, *entry.args]
    raw: RawRun | None = _precheck(entry, plugins_dir)
    if raw is None:
        body: bytes = json.dumps(
            {"schema": 1, "id": entry.id, "options": entry.options}
        ).encode()
        raw = await run_script(
            launch_argv(entry, plugins_dir), body, plugins_dir, entry.timeout
        )
    return judge(entry, raw, shown)


# ============================================================================
# State
# ============================================================================


class AlarmObservation(NamedTuple):
    entry_id: str
    sequence: int
    ts: float
    ok: bool
    items: tuple[dict[str, Any], ...]


class EntryState:
    """What one entry's runs have produced, in memory only. Only the event
    loop touches it."""

    def __init__(self, entry: PluginEntry) -> None:
        self.entry: PluginEntry = entry
        self.status: str = "pending"
        self.detail: str | None = None
        self.failure: dict[str, Any] | None = None
        self.ts: float | None = None  # start of the latest finished run
        self.duration_ms: int | None = None
        # Full card id -> card, from the last good run, in the script's order.
        self.cards: dict[str, dict[str, Any]] = {}
        self.level_since: dict[str, float] = {}
        self.points: dict[str, deque[tuple[float, dict[str, Any]]]] = {}
        self.first_good_ts: float | None = None
        self.last_good_ts: float | None = None
        self.good_seq: int = 0  # good runs so far
        self.recorded_seq: int = 0  # the good run the history file has last
        self.outage_marked: bool = False
        self.deadline: float | None = None  # monotonic; past it the poller is stuck
        self.logged: tuple[str, str | None] | None = None
        self.run_seq = 0
        self.alarm_observation: AlarmObservation | None = None


def _charted(card: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    for w in card["widgets"]:
        if w["type"] == "chart":
            keys.extend(k for k in w["series"] if k not in keys)
    return keys


def _mark_outage(st: EntryState, ts: float) -> None:
    """One break in every live chart per outage, not one per failed run."""
    if not st.outage_marked:
        for window in st.points.values():
            window.append((ts, {}))
        st.outage_marked = True


def apply_outcome(
    st: EntryState, outcome: Outcome, ts: float, duration_ms: int
) -> None:
    """Record a finished run. The latest run decides what is shown."""
    st.ts = ts
    st.duration_ms = duration_ms
    st.run_seq += 1
    entry: PluginEntry = st.entry
    if outcome.cards is None:
        st.status, st.detail, st.failure = "error", outcome.detail, outcome.failure
        _mark_outage(st, ts)
        st.alarm_observation = _alarm_observation(st)
        return
    new: dict[str, dict[str, Any]] = {f"{entry.id}.{c['id']}": c for c in outcome.cards}
    for fid, card in new.items():
        old: dict[str, Any] | None = st.cards.get(fid)
        if old is None or old["level"] != card["level"]:
            st.level_since[fid] = ts
        window: deque[tuple[float, dict[str, Any]]] = st.points.setdefault(
            fid, deque(maxlen=POINTS)
        )
        # A changed unit starts a fresh live trace for that series. Persisted
        # history keeps both units; only the in-memory window is affected.
        for key, series in card["series"].items():
            if (
                old is not None
                and old["series"].get(key, {}).get("unit") != series["unit"]
            ):
                for _, values in window:
                    values.pop(key, None)
        window.append((ts, {k: card["series"][k]["value"] for k in _charted(card)}))
    for fid in list(st.cards):
        if fid not in new:
            st.level_since.pop(fid, None)
            st.points.pop(fid, None)
    st.cards = new
    st.status, st.detail, st.failure = "ok", None, None
    if st.first_good_ts is None:
        st.first_good_ts = ts
    st.last_good_ts = ts
    st.good_seq += 1
    st.outage_marked = False
    st.alarm_observation = _alarm_observation(st)


def current(
    st: EntryState, mono: float | None = None
) -> tuple[str, str | None, dict[str, Any] | None]:
    """(status, detail, failure), with a stuck poller read as an error."""
    if mono is None:
        mono = time.monotonic()
    if st.deadline is not None and mono > st.deadline:
        return (
            "error",
            "runner stalled",
            {
                "kind": "runner_stalled",
                "where": None,
                "problem": "no run finished in time",
                "got": None,
                "argv": [st.entry.plugin, *st.entry.args],
                "exit_code": None,
                "stdout": "",
                "stdout_bytes": 0,
                "stdout_truncated": False,
                "stderr": "",
                "stderr_truncated": False,
                "contract": CONTRACT_URL,
            },
        )
    return st.status, st.detail, st.failure


ENTRIES: Final[list[PluginEntry]] = read_plugin_entries(core._CONFIG)
STATES: Final[dict[str, EntryState]] = {e.id: EntryState(e) for e in ENTRIES}


def _log_outcome(st: EntryState, outcome: Outcome) -> None:
    """One log line per change of outcome, with the head of stderr."""
    key: tuple[str, str | None] = (
        ("ok", None) if outcome.cards is not None else ("error", outcome.detail)
    )
    if key == st.logged:
        return
    first: bool = st.logged is None
    st.logged = key
    if outcome.cards is not None:
        if not first:
            core.logger.info("Plugin card %s: ok again", st.entry.id)
        return
    # On one line: a script's newlines must not forge log lines of their own.
    stderr: str = " ".join(((outcome.failure or {}).get("stderr") or "").split())
    core.logger.warning(
        "Plugin card %s failed: %s%s",
        st.entry.id,
        outcome.detail,
        f" (stderr: {stderr[:500]})" if stderr else "",
    )


async def run_entry(st: EntryState, plugins_dir: Path = PLUGINS_DIR) -> None:
    """One run of an entry, applied to its state."""
    ts: float = time.time()
    started: float = time.monotonic()
    outcome: Outcome = await execute(st.entry, plugins_dir)
    apply_outcome(st, outcome, ts, round((time.monotonic() - started) * 1000))
    _log_outcome(st, outcome)


def _record_internal_error(st: EntryState, started: float) -> None:
    """A run the server itself failed to handle counts as a failed run. If
    recording that fails too (the first error may have come from apply_outcome),
    the state is set directly: the loop must survive, and the card must say
    what happened rather than "runner stalled" a minute later."""
    entry: PluginEntry = st.entry
    outcome: Outcome = judge(
        entry,
        RawRun(
            "internal_error",
            "plugin processing failed (see server log)",
            None,
            b"",
            0,
            b"",
            0,
        ),
        [entry.plugin, *entry.args],
    )
    ts = time.time()
    duration_ms = round((time.monotonic() - started) * 1000)
    try:
        apply_outcome(st, outcome, ts, duration_ms)
        _log_outcome(st, outcome)
    except Exception:
        core.logger.exception("plugin card %s: cannot record the failure", entry.id)
        st.status, st.detail, st.failure = "error", outcome.detail, outcome.failure
        st.ts, st.duration_ms = ts, duration_ms
        st.run_seq += 1
        st.alarm_observation = _alarm_observation(st)
        _mark_outage(st, ts)


async def _entry_loop(
    st: EntryState,
    plugins_dir: Path,
    on_observation: Callable[[AlarmObservation], Awaitable[None]] | None = None,
) -> None:
    """Run, then sleep the rest of the interval, so an entry never overlaps itself."""
    entry: PluginEntry = st.entry
    st.deadline = time.monotonic() + entry.timeout + STALL_GRACE
    while True:
        started: float = time.monotonic()
        try:
            await run_entry(st, plugins_dir)
        except Exception:
            core.logger.exception("plugin card %s: run failed", entry.id)
            _record_internal_error(st, started)
        if on_observation is not None and st.alarm_observation is not None:
            try:
                await on_observation(st.alarm_observation)
            except Exception:
                core.logger.exception(
                    "plugin alarm history: could not save observation"
                )
        pause: float = max(1.0, entry.interval - (time.monotonic() - started))
        st.deadline = time.monotonic() + pause + entry.timeout + STALL_GRACE
        await asyncio.sleep(pause)


async def plugin_cards_runner(
    states: Mapping[str, EntryState] | None = None,
    plugins_dir: Path = PLUGINS_DIR,
    on_observation: Callable[[AlarmObservation], Awaitable[None]] | None = None,
) -> None:
    """Background task: every entry's loop. Started only when entries exist."""
    chosen: Mapping[str, EntryState] = STATES if states is None else states
    await asyncio.gather(
        *(_entry_loop(st, plugins_dir, on_observation) for st in chosen.values())
    )


# ============================================================================
# Views: the API, alarm rows, history, /text
# ============================================================================


def _points(st: EntryState, fid: str, card: dict[str, Any]) -> dict[str, Any]:
    keys: list[str] = _charted(card)
    rows: deque[tuple[float, dict[str, Any]]] = st.points.get(fid, deque())
    return {
        "t": [t for t, _ in rows],
        "series": {k: [values.get(k) for _, values in rows] for k in keys},
    }


def snapshot(
    now: float,
    states: Mapping[str, EntryState] | None = None,
    mono: float | None = None,
) -> dict[str, Any]:
    """/api/plugin-cards: every entry's latest run and every card, in config
    order then the script's order. Reads state only."""
    chosen: Mapping[str, EntryState] = STATES if states is None else states
    entries: dict[str, Any] = {}
    cards: list[dict[str, Any]] = []
    for st in chosen.values():
        e: PluginEntry = st.entry
        status, detail, failure = current(st, mono)
        entries[e.id] = {
            "status": status,
            "detail": detail,
            "ts": st.ts,
            "duration_ms": st.duration_ms,
            "failure": failure,
        }
        base: dict[str, Any] = {
            "entry": e.id,
            "plugin": e.plugin,
            "interval": e.interval,
            "history": e.history,
            "status": status,
            "detail": detail,
            "ts": st.ts,
        }
        if not st.cards:
            # No good run since start: one placeholder, the only id without a dot.
            cards.append(
                {
                    "id": e.id,
                    "title": e.title,
                    "wide": False,
                    "level": None,
                    "level_since": None,
                    "summary": None,
                    "info": e.info,
                    "series": {},
                    "widgets": [],
                    "points": None,
                    **base,
                    "history": False,
                }
            )
            continue
        for fid, card in st.cards.items():
            info = e.info if e.info is not None else card["info"]
            if status == "ok":
                cards.append(
                    {
                        "id": fid,
                        "title": card["title"],
                        "wide": card["wide"],
                        "level": card["level"],
                        "level_since": st.level_since.get(fid),
                        "summary": card["summary"],
                        "info": info,
                        "series": card["series"],
                        "widgets": card["widgets"],
                        "points": _points(st, fid, card),
                        **base,
                    }
                )
            else:
                cards.append(
                    {
                        "id": fid,
                        "title": card["title"],
                        "wide": card["wide"],
                        "level": None,
                        "level_since": None,
                        "summary": None,
                        "info": info,
                        "series": {},
                        "widgets": [],
                        "points": None,
                        **base,
                    }
                )
    return {"schema": 1, "now": now, "entries": entries, "cards": cards}


def _alarm_row(
    fid: str, card: dict[str, Any], since: float | None, initial: bool
) -> dict[str, Any]:
    return {
        "source": "plugin_cards",
        "key": f"card/{fid}",
        "text": f"{card['title']}: {card['summary'] or card['level']}",
        "severity": card["level"],
        "value": None,
        "since": since,
        "initial": initial,
    }


def _alarm_observation(st: EntryState) -> AlarmObservation:
    """Capture the completed run, independently of the runner's live deadline."""
    assert st.ts is not None
    return AlarmObservation(
        st.entry.id,
        st.run_seq,
        st.ts,
        st.status == "ok",
        tuple(
            _alarm_row(fid, card, st.ts, False)
            for fid, card in st.cards.items()
            if st.status == "ok" and card["level"] in ("warning", "critical")
        ),
    )


def alarm_rows(
    states: Mapping[str, EntryState] | None = None, mono: float | None = None
) -> dict[str, Any] | None:
    """Rows for /api/alarms: cards at warning or critical in ``active``; cards
    of a now-failing entry that were alarming at its last good run in
    ``last_known``. None when no entry is configured."""
    chosen: Mapping[str, EntryState] = STATES if states is None else states
    if not chosen:
        return None
    active: list[dict[str, Any]] = []
    last_known: list[dict[str, Any]] = []
    good: int = 0
    failing: list[str] = []
    count: int = 0
    oldest: float | None = None
    for entry_id, st in chosen.items():
        status, _, _ = current(st, mono)
        if status == "ok":
            good += 1
            if st.last_good_ts is not None:
                oldest = (
                    st.last_good_ts if oldest is None else min(oldest, st.last_good_ts)
                )
        elif status == "error":
            failing.append(entry_id)
        for fid, card in st.cards.items():
            if status == "ok":
                count += 1
            if card["level"] not in ("warning", "critical"):
                continue
            since: float | None = st.level_since.get(fid)
            initial: bool = since is not None and since == st.first_good_ts
            if status == "ok":
                active.append(_alarm_row(fid, card, since, initial))
            elif status == "error":
                last_known.append(
                    {
                        **_alarm_row(fid, card, since, initial),
                        "last_observed": st.last_good_ts,
                    }
                )
    source: dict[str, Any] = {
        "status": "ok" if good else ("error" if failing else "pending"),
        "ts": oldest,
        "cards": count,
    }
    if good and good < len(chosen):
        source["partial"] = True
    # Named, so the Alarms card can say which checks are failing: a failing
    # entry has no alarm row of its own and must not read as "all clear".
    if failing:
        source["failing"] = sorted(failing)
    return {"active": active, "last_known": last_known, "source": source}


def alarm_findings(known: Collection[str] = ()) -> dict[str, Any]:
    """Only successful runs can clear their cards, including deliberately removed cards.

    Existing source/key identities stay unchanged. Failed and pending entries
    provide no checked keys, even when they still have last-good card contents.
    """
    view = alarm_rows()
    checked = set()
    for entry_id, st in STATES.items():
        if current(st)[0] == "ok":
            checked.update(f"card/{fid}" for fid in st.cards)
            checked.update(key for key in known if key.startswith(f"card/{entry_id}."))
    return {
        "alarm_items": view["active"] if view else [],
        "checked": sorted(checked),
        "source": view["source"] if view else {"status": "absent", "cards": 0},
    }


def _round(value: int | float | None) -> int | float | None:
    if isinstance(value, float):
        return float(f"{value:.6g}")
    return value


def history_block(
    states: Mapping[str, EntryState] | None = None, mono: float | None = None
) -> tuple[dict[str, Any] | None, dict[str, int]]:
    """The record's plugin_cards block and the good runs it holds (for
    mark_recorded once the record is saved). Per card of a history entry: a
    reading when there was a good run since the last stored record, a failure
    when the entry is failing, nothing otherwise."""
    chosen: Mapping[str, EntryState] = STATES if states is None else states
    cards: dict[str, Any] = {}
    marks: dict[str, int] = {}
    for st in chosen.values():
        e: PluginEntry = st.entry
        if not e.history:
            continue
        status, detail, _ = current(st, mono)
        if status == "ok" and st.good_seq != st.recorded_seq:
            for fid, card in st.cards.items():
                cards[fid] = {
                    "title": card["title"],
                    "plugin": e.plugin,
                    "observed_at": st.last_good_ts,
                    "level": card["level"],
                    "series": {
                        k: {
                            "value": _round(s["value"]),
                            "label": s["label"],
                            "unit": s["unit"],
                        }
                        for k, s in card["series"].items()
                    },
                }
            marks[e.id] = st.good_seq
        elif status == "error":
            for fid, card in st.cards.items():
                cards[fid] = {
                    "title": card["title"],
                    "plugin": e.plugin,
                    "status": "error",
                    "detail": detail,
                }
    return ({"schema": 1, "cards": cards} if cards else None), marks


def mark_recorded(
    marks: Mapping[str, int], states: Mapping[str, EntryState] | None = None
) -> None:
    """After the record is saved: its readings are not written again."""
    chosen: Mapping[str, EntryState] = STATES if states is None else states
    for eid, seq in marks.items():
        st: EntryState | None = chosen.get(eid)
        if st is not None:
            st.recorded_seq = max(st.recorded_seq, seq)


@router.get("/api/plugin-cards")
async def plugin_cards() -> Response:
    """Every plugin card: its latest run, values and live chart window, and
    each entry's failure report. Never starts a run."""
    return Response(
        content=json.dumps(snapshot(time.time()), allow_nan=False),
        media_type="application/json",
    )
