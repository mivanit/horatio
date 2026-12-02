"""Moving source must not relocate an installed instance's assets or state."""

from __future__ import annotations

import ast
import asyncio
import json
import subprocess
import sys
from pathlib import Path

from tests.support import ROOT

# The application's files, lowest first: each may import only the ones before it
# (docs/development.md, "Where server code goes").
IMPORT_ORDER: tuple[str, ...] = (
    "core",
    "notify",
    "processes",
    "system",
    "services",
    "plugincards",
    "containers",
    "container_snapshot",
    "alarm_state",
    "alarms",
    "history",
    "text",
    "app",
)
# These take inputs and return data; they import none of the files above.
LIBRARIES: frozenset[str] = frozenset(
    {"drive_presence", "hostcheck", "hwmon", "measurements", "netio", "storage", "zfs"}
)


def test_source_layout_preserves_root_state_from_another_working_directory(
    app_dir: Path,
    tmp_path: Path,
) -> None:
    from horatio import core

    config = json.loads((app_dir / "config.json").read_text())
    config["title"] = "Existing installation"
    (app_dir / "config.json").write_text(json.dumps(config))
    (app_dir / ".password").write_text(core._hash_password("fixture-password"))
    (app_dir / "logs").mkdir(exist_ok=True)
    (app_dir / "logs" / "history.jsonl").write_text("existing history\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "config.json").write_text('{"title":"wrong configuration"}')
    code = """
import json, sys
sys.path.insert(0, sys.argv[1])
from horatio import app, core
print(json.dumps({
    "title": core._CONFIG["title"],
    "password": core._verify_password("fixture-password"),
    "history": core.HISTORY_FILE.read_text(),
    "version": core.VERSION,
    "index": core.INDEX_FILE.is_file(),
    "static": core.STATIC_DIR.is_dir(),
    "themes": core.THEMES_DIR.is_dir(),
    "tui": (core.SOURCE_DIR / "tui.py").is_file(),
    "state": app.APP.state is core.state,
}))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(app_dir / "python")],
        cwd=elsewhere,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "title": "Existing installation",
        "password": True,
        "history": "existing history\n",
        "version": (app_dir / "VERSION").read_text().strip(),
        "index": True,
        "static": True,
        "themes": True,
        "tui": True,
        "state": True,
    }
    assert not (app_dir / "python" / "logs").exists()
    assert not (app_dir / "python" / "config.json").exists()


def test_config_warnings_from_loading_reach_server_log(app_dir: Path) -> None:
    """config.json is read while the package loads, before setup_logging opens
    server.log: its warnings used to reach only stderr (the journal)."""
    config = json.loads((app_dir / "config.json").read_text())
    config["history"] = {**config.get("history", {}), "sample_count": 0}
    (app_dir / "config.json").write_text(json.dumps(config))
    code = """
import sys
sys.path.insert(0, sys.argv[1])
from horatio import app, core
app.setup_logging()
core.logger.info("logging is set up")
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(app_dir / "python")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    warning = "config.json history.sample_count=0 is invalid"
    # Still printed when it happens, as before.
    assert warning in result.stderr
    log = (app_dir / "logs" / "server.log").read_text().splitlines()
    assert [line for line in log if warning in line], log
    first = next(i for i, line in enumerate(log) if warning in line)
    assert "[WARNING]" in log[first]
    assert first < next(i for i, line in enumerate(log) if "logging is set up" in line)
    # Once only: setup_logging takes the startup handler off the logger.
    assert sum(warning in line for line in log) == 1


def test_glances_proxy_is_the_last_api_route() -> None:
    """The proxy matches every /api/ path, so a route registered after it would
    be answered by Glances instead."""
    from fastapi.routing import iter_route_contexts

    from horatio import app

    paths = [route.path for route in iter_route_contexts(app.APP.routes)]
    api = [path for path in paths if path is not None and path.startswith("/api/")]
    assert len(api) > 20, api
    assert api[-1] == "/api/{path:path}", api[-5:]


def test_endpoint_list_matches_the_routes() -> None:
    """/api/list-endpoints is written by hand. Every route it names must exist
    (or be a Glances plugin the proxy passes through, or a history side field),
    and every route except the proxy and the field pattern must be named."""
    from fastapi.routing import iter_route_contexts

    from horatio import app, core

    real = {
        route.path.removeprefix("/api")
        for route in iter_route_contexts(app.APP.routes)
        if route.path and route.path.startswith("/api/")
    }
    listed = set(json.loads(bytes(asyncio.run(app.list_endpoints()).body))["endpoints"])
    passthrough = {f"/4/{plugin}" for plugin in app.GLANCES_PROXY_PLUGINS}
    fields = {f"/history/field/{name}" for name in core.HISTORY_SIDE_FIELDS}
    assert listed - real - passthrough - fields == set(), "listed but not served"
    assert fields <= listed, "every history side field is listed"
    unlisted = real - listed - {"/{path:path}", "/history/field/{name}"}
    assert unlisted == set(), "served but not listed"


def test_application_state_is_the_shared_state() -> None:
    """The files below app.py read runtime settings from core.state. The
    application must hand out that same object, or they would read defaults."""
    from horatio import app, core

    assert app.APP.state is core.state


def test_package_files_import_only_downward() -> None:
    """A file of the package imports only files earlier in IMPORT_ORDER. Two
    files that import each other work or fail depending on which loads first,
    and nothing else would report a new upward import."""
    package = ROOT / "python" / "horatio"
    files = {path.stem for path in package.glob("*.py")} - {"__init__", "__main__"}
    assert files == set(IMPORT_ORDER) | LIBRARIES, (
        "a new file needs a place in IMPORT_ORDER or LIBRARIES"
    )
    for name in sorted(files):
        imported: set[str] = set()
        for node in ast.walk(ast.parse((package / f"{name}.py").read_text())):
            if isinstance(node, ast.ImportFrom):
                # `from . import x` and `from .x import y` are the package too.
                module = node.module or ""
                if node.level:
                    module = f"horatio.{module}".rstrip(".")
                if module == "horatio":
                    imported.update(alias.name for alias in node.names)
                elif module.startswith("horatio."):
                    imported.add(module.split(".")[1])
            elif isinstance(node, ast.Import):
                imported.update(
                    alias.name.split(".")[1]
                    for alias in node.names
                    if alias.name.startswith("horatio.")
                )
        allowed: set[str] = set(LIBRARIES) - {name}
        if name in IMPORT_ORDER:
            allowed.update(IMPORT_ORDER[: IMPORT_ORDER.index(name)])
        assert imported <= allowed, f"{name}.py imports {sorted(imported - allowed)}"
