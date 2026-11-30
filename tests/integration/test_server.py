from __future__ import annotations

import http.client
import os
import time
import urllib.parse
from collections.abc import Callable
from datetime import datetime
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from tests.support import ROOT, describe

# Expected response shapes per endpoint (path -> validator)
SCHEMAS: dict[str, Callable[[Any], bool]] = {
    "/api/4/cpu": lambda d: isinstance(d, dict) and "total" in d,
    "/api/4/mem": lambda d: (
        isinstance(d, dict) and {"used", "total", "percent"} <= d.keys()
    ),
    "/api/4/memswap": lambda d: (
        isinstance(d, dict) and {"used", "total", "percent"} <= d.keys()
    ),
    "/api/4/network": lambda d: (
        isinstance(d, list) and all("interface_name" in e for e in d)
    ),
    "/api/disk-io": lambda d: (
        isinstance(d, dict)
        and d.get("accounting_basis") == "whole_devices_v1"
        and isinstance(d.get("drives"), list)
    ),
    "/api/network-io": lambda d: (
        isinstance(d, dict)
        and d.get("accounting_basis") == "physical_interfaces_v1"
        and isinstance(d.get("interfaces"), list)
    ),
    "/api/4/diskio": lambda d: isinstance(d, list) and all("disk_name" in e for e in d),
    "/api/4/fs": lambda d: (
        isinstance(d, list)
        and all({"device_name", "mnt_point", "inodes_percent"} <= e.keys() for e in d)
    ),
    "/api/4/sensors": lambda d: isinstance(d, list),
    "/api/4/load": lambda d: (
        isinstance(d, dict) and {"min1", "min5", "min15"} <= d.keys()
    ),
    "/api/4/gpu": lambda d: isinstance(d, list),
    # The heavy fields are left out here and served by /api/history/field/<name>.
    "/api/history": lambda d: (
        isinstance(d, dict)
        and {"records", "count", "skipped_lines", "cutoff", "now"} <= d.keys()
        and not any(k in r for r in d["records"] for k in ("temps", "processes", "ip"))
    ),
    "/api/history/field/temps": lambda d: (
        isinstance(d, dict)
        and d.get("field") == "temps"
        and isinstance(d.get("records"), list)
        and all(
            set(r.keys())
            <= {"timestamp", "temps", "sensor_schema", "sensor_meta", "collection"}
            for r in d["records"]
        )
    ),
    "/api/history/field/processes": lambda d: (
        isinstance(d, dict)
        and d.get("field") == "processes"
        and isinstance(d.get("records"), list)
        and all(
            set(r.keys()) <= {"timestamp", "processes", "collection"}
            for r in d["records"]
        )
    ),
    "/api/cpu-info": lambda d: (
        isinstance(d, dict) and "model" in d and "logical_cores" in d
    ),
    "/api/gpu-info": lambda d: isinstance(d, list),
    "/api/ip-info": lambda d: (
        isinstance(d, dict) and {"lan", "public", "tailscale"} <= d.keys()
    ),
    # The sanitized route: never a raw cmdline.
    "/api/processlist": lambda d: (
        isinstance(d, list)
        and not any("cmdline" in p for p in d if isinstance(p, dict))
    ),
    "/api/history/settings": lambda d: (
        isinstance(d, dict)
        and {
            "record_interval",
            "sample_duration",
            "sample_count",
            "ping_enabled",
            "processes_enabled",
            "process_count",
            "defaults",
            "password_configured",
        }
        <= d.keys()
        and {"processes_enabled", "process_count"} <= d["defaults"].keys()
    ),
    "/api/ping": lambda d: isinstance(d, dict) and ("disabled" in d or "targets" in d),
    "/api/gpu-processes": lambda d: (
        isinstance(d, list)
        and all(
            {
                "gpu_index",
                "pid",
                "gpu_memory_mib",
                "gpu_util_percent",
                "gpu_mem_util_percent",
            }
            <= p.keys()
            for p in d
        )
    ),
    "/api/disk-processes": lambda d: (
        isinstance(d, list) or (isinstance(d, dict) and ("error" in d or "status" in d))
    ),
    "/api/network-processes": lambda d: (
        isinstance(d, list) or (isinstance(d, dict) and ("error" in d or "status" in d))
    ),
    "/api/mail": lambda d: (
        isinstance(d, dict)
        and {"status", "count", "messages"} <= d.keys()
        and isinstance(d["messages"], list)
    ),
    "/api/storage-health": lambda d: (
        isinstance(d, dict) and {"status", "age_sec", "path"} <= d.keys()
    ),
    "/api/sensors": lambda d: (
        isinstance(d, dict) and {"status", "age_sec", "path"} <= d.keys()
    ),
    "/api/alarms": lambda d: (
        isinstance(d, dict)
        and {"now", "sources", "active", "held", "recent"} <= d.keys()
        and {"state", "sensors", "dashboard", "services"} <= d["sources"].keys()
        and all(isinstance(d[k], list) for k in ("active", "held", "recent"))
    ),
    "/config.json": lambda d: isinstance(d, dict),
    "/api/plugin-cards": lambda d: (
        isinstance(d, dict)
        and d.get("schema") == 1
        and isinstance(d.get("cards"), list)
        and isinstance(d.get("entries"), dict)
    ),
}


pytestmark: pytest.MarkDecorator = pytest.mark.integration

REQUIRED_ENDPOINTS: list[str] = [
    "/api/disk-io",
    "/api/network-io",
    "/",
    "/config.json",
    "/static/app.js",
    "/api/4/cpu",
    "/api/4/mem",
    "/api/4/memswap",
    "/api/4/network",
    "/api/4/diskio",
    "/api/4/fs",
    "/api/4/sensors",
    "/api/4/load",
    "/api/history",
    "/api/history/field/temps",
    "/api/history/field/processes",
    "/api/cpu-info",
    "/api/ip-info",
    "/api/processlist",
    "/api/history/settings",
    "/api/ping",
    "/api/mail",
    "/api/storage-health",
    "/api/sensors",
    "/api/alarms",
    "/api/services",
    "/api/services/history",
    "/api/plugin-cards",
    "/api/history/field/plugin_cards",
    # These return HTTP 200 with empty data or an error payload when tools
    # are unavailable; server errors and timeouts still indicate a failure.
    "/api/gpu-info",
    "/api/gpu-processes",
    "/api/disk-processes",
    "/api/network-processes",
]
CUSTOM_ENDPOINTS: list[str] = [
    "/api/disk-io",
    "/api/network-io",
    "/api/history",
    "/api/history/field/temps",
    "/api/history/field/processes",
    "/api/cpu-info",
    "/api/ip-info",
    "/api/processlist",
    "/api/history/settings",
    "/api/ping",
    "/api/mail",
    "/api/storage-health",
    "/api/sensors",
    "/api/alarms",
    "/api/services",
    "/api/services/history",
    "/api/plugin-cards",
    "/api/history/field/plugin_cards",
    "/api/version",
]


@pytest.mark.parametrize("path", REQUIRED_ENDPOINTS)
def test_endpoint(live_server: str, path: str) -> None:
    response: httpx.Response = httpx.get(f"{live_server}{path}", timeout=10)
    assert response.status_code == 200, response.text
    validator: Callable[[Any], bool] | None = SCHEMAS.get(path)
    if validator is not None:
        data: Any = response.json()
        assert validator(data), describe(data)


def test_optional_gpu_endpoint(live_server: str) -> None:
    response: httpx.Response = httpx.get(f"{live_server}/api/4/gpu", timeout=10)
    # Glances reports an unavailable plugin with this specific HTTP 400 body.
    # Other failures, including errors inside an available plugin, must fail CI.
    if response.status_code == 400 and response.json().get("detail", "").startswith(
        "Unknown plugin gpu (available plugins:"
    ):
        pytest.skip("Glances GPU plugin is unavailable on this host")
    assert response.status_code == 200, response.text
    data: Any = response.json()
    assert SCHEMAS["/api/4/gpu"](data), describe(data)


def test_version_and_revalidation(live_server: str) -> None:
    response: httpx.Response = httpx.get(f"{live_server}/api/version", timeout=10)
    assert response.status_code == 200
    # The fixture copies VERSION but is not a git checkout, so there is no build.
    assert response.json() == {
        "version": (ROOT / "VERSION").read_text().strip(),
        "build": None,
    }
    # An update must reach open browsers: the page and its assets revalidate.
    for path in ("/", "/static/app.js", "/static/style.css"):
        response = httpx.get(f"{live_server}{path}", timeout=10)
        assert response.status_code == 200, path
        assert response.headers.get("cache-control") == "no-cache", path
    etag: str = response.headers["etag"]
    response = httpx.get(
        f"{live_server}/static/style.css", headers={"If-None-Match": etag}, timeout=10
    )
    assert response.status_code == 304
    assert response.headers.get("cache-control") == "no-cache"


@pytest.mark.parametrize(
    "path", ["/api/4/processlist", "/api/4/all", "/api/4/processes/1", "/docs"]
)
def test_private_endpoints(live_server: str, path: str) -> None:
    response: httpx.Response = httpx.get(f"{live_server}{path}", timeout=10)
    assert response.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/api/4/x/../processlist",
        "/api/4/./all",
        "/api/4/%2e%2e/4/processlist",
        "/api/4/process%256cist",
        "/api/4/a%256cl",
        "/api/%2e%2e/api/4/processlist",
        "/api/../api/4/processlist",
        "/api/4/cpu/../processlist",
        "/api/4/config",
    ],
)
def test_private_endpoints_with_raw_paths(live_server: str, path: str) -> None:
    # httpx normalizes dot segments; http.client sends the original spelling.
    host: urllib.parse.SplitResult = urllib.parse.urlsplit(live_server)
    assert host.hostname is not None
    connection: http.client.HTTPConnection = http.client.HTTPConnection(
        host.hostname, host.port, timeout=10
    )
    try:
        connection.request("GET", path)
        assert connection.getresponse().status == 404
    finally:
        connection.close()


@pytest.mark.parametrize(
    "path,want_color",
    [
        ("/text", True),
        ("/text?style=simple", False),
        ("/text?style=unicode", True),
        ("/text?style=unicode&color=off&view=history", False),
    ],
)
def test_text_color(live_server: str, path: str, want_color: bool) -> None:
    response: httpx.Response = httpx.get(f"{live_server}{path}", timeout=10)
    assert response.status_code == 200
    assert ("\033[" in response.text) == want_color


@pytest.mark.parametrize("path", CUSTOM_ENDPOINTS)
def test_endpoint_listing(live_server: str, path: str) -> None:
    response: httpx.Response = httpx.get(
        f"{live_server}/api/list-endpoints", timeout=10
    )
    assert response.status_code == 200
    assert path.removeprefix("/api") in response.json().get("endpoints", [])


@pytest.fixture(scope="module")
def record_data(live_server: str) -> dict[str, Any]:
    response: httpx.Response = httpx.post(
        f"{live_server}/api/history/record", timeout=30
    )
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    assert result.get("record"), result
    return result


def test_plugin_card_end_to_end(live_server: str) -> None:
    """The conftest's plugin runs, its card is served, its warning is an alarm,
    and /text lists it in plain ASCII."""
    deadline: float = time.monotonic() + 30
    while True:
        body: dict[str, Any] = httpx.get(
            f"{live_server}/api/plugin-cards", timeout=10
        ).json()
        cards: dict[str, Any] = {c["id"]: c for c in body["cards"]}
        if cards.get("itest.probe", {}).get("status") == "ok":
            break
        assert time.monotonic() < deadline, body
        time.sleep(0.5)
    card: dict[str, Any] = cards["itest.probe"]
    assert (card["level"], card["summary"], card["title"]) == (
        "warning",
        "load \u2265 limit",
        "Probe",
    )
    assert card["series"] == {"n": {"value": 1, "label": "N", "unit": ""}}
    assert body["entries"]["itest"]["status"] == "ok"
    assert body["entries"]["itest"]["failure"] is None
    alarms: dict[str, Any] = httpx.get(f"{live_server}/api/alarms", timeout=30).json()
    rows: list[dict[str, Any]] = [
        r for r in alarms["active"] if r["source"] == "plugin_cards"
    ]
    assert [(r["key"], r["severity"]) for r in rows] == [
        ("card/itest.probe", "warning")
    ]
    assert alarms["sources"]["plugin_cards"]["status"] == "ok"
    # The plugin callback records an occurrence without waiting for the 30 s tracker.
    while True:
        events = httpx.get(
            f"{live_server}/api/alarms/history?hours=1", timeout=30
        ).json()["events"]
        raised = [
            e
            for e in events
            if e.get("source") == "plugin_cards" and e.get("event") == "raised"
        ]
        if raised or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    assert raised and raised[0]["key"] == "card/itest.probe"
    assert raised[0]["initial_severity"] == "warning"
    text: str = httpx.get(f"{live_server}/text?style=simple", timeout=30).text
    assert text.isascii()
    assert "Probe" in text and "load ? limit" in text


def test_text_and_downloaded_client(live_server: str) -> None:
    base: str = live_server
    r: httpx.Response
    r = httpx.get(f"{base}/text?style=simple", timeout=10)
    assert r.text.isascii(), "GET /text?style=simple is 7-bit"
    r = httpx.get(f"{base}/text?height=12&color=256", timeout=10)
    assert (
        r.status_code == 200 and r.text.count("\n") <= 12 and ("\x1b[38;5;" in r.text)
    ), "GET /text?height=12&color=256 fits and uses 256 colours"
    r = httpx.get(f"{base}/tui.py", timeout=10)
    assert r.status_code == 200 and "def detect(" in r.text, (
        "GET /tui.py serves the client"
    )
    if r.status_code == 200:
        served_tui: dict[str, Any] = {"__name__": "served_tui"}
        exec(compile(r.text, "<served tui.py>", "exec"), served_tui)
        with patch.dict(os.environ, {"HORATIO_URL": ""}):
            assert served_tui["default_url"]() == base, (
                "downloaded TUI defaults to the server that served it"
            )
    r = httpx.get(f"{base}/help", timeout=10)
    assert r.status_code == 200 and "/text" in r.text and ("/api/history" in r.text), (
        "GET /help"
    )
    r = httpx.get(f"{base}/text?style=fancy", timeout=10)
    assert r.status_code == 400, f"GET /text?style=fancy is 400: status={r.status_code}"
    r = httpx.get(f"{base}/text?width=abc", timeout=10)
    assert r.status_code == 400 and "/help" in r.text, "a bad number is the usage line"
    r = httpx.get(f"{base}/text?width=&height=", timeout=10)
    assert r.status_code == 200, "an empty number (unset $COLUMNS) is the default"


def test_history_response(live_server: str, record_data: dict[str, Any]) -> None:
    base: str = live_server
    r: httpx.Response
    # ── /api/history returns RAW records (no downsampling) ───────
    r = httpx.get(f"{base}/api/history?hours=24", timeout=30)
    assert r.status_code == 200, "GET /api/history"
    h: dict[str, Any] = r.json()
    assert "raw_count" not in h and "max_points" not in h, (
        f"history response has no downsampling keys (raw_count/max_points): {describe(h)}"
    )
    assert h.get("count") == len(h.get("records", [])), (
        f"history count == number of raw records returned: count={h.get('count')} records={len(h.get('records', []))}"
    )
    assert {"truncated", "recording"} <= h.keys(), (
        f"history response keeps truncated + recording: {describe(h)}"
    )
    assert all(("ip" not in rec for rec in h.get("records", []))), (
        "GET /api/history strips ip from every record"
    )


@pytest.mark.parametrize("field", ["temps", "processes"])
def test_populated_history_field_schema(
    live_server: str, record_data: dict[str, Any], field: str
) -> None:
    path = f"/api/history/field/{field}"
    response = httpx.get(f"{live_server}{path}?hours=24", timeout=30)
    assert response.status_code == 200
    data = response.json()
    assert SCHEMAS[path](data), describe(data)
    recorded = record_data["record"]
    row = next(r for r in data["records"] if r["timestamp"] == recorded["timestamp"])
    assert row["collection"] == recorded["collection"]
    if field in recorded:
        assert row[field] == recorded[field]
    if field == "temps":
        assert row["sensor_schema"] == recorded["sensor_schema"]
        assert row["sensor_meta"] == {"temps": recorded["sensor_meta"].get("temps", {})}


def test_incremental_history_and_compression(
    live_server: str, record_data: dict[str, Any]
) -> None:
    base: str = live_server
    r: httpx.Response
    h: dict[str, Any]
    # ── Incremental history (since=) and gzip ────────────────────
    h = httpx.get(f"{base}/api/history?hours=24", timeout=30).json()
    assert "cutoff" in h, "history response carries cutoff"
    newest: Any = max(
        (r["timestamp"] for r in h.get("records", [])),
        key=lambda t: datetime.fromisoformat(t.replace("Z", "+00:00")),
        default=None,
    )
    if newest:
        newest_ts: float = datetime.fromisoformat(
            newest.replace("Z", "+00:00")
        ).timestamp()
        r = httpx.get(
            f"{base}/api/history",
            params={"hours": 24, "since": newest},
            timeout=30,
        )
        d: dict[str, Any] = r.json()
        # The background initial sample can land between the two reads, so
        # the contract is "strictly newer", not "nothing".
        assert (
            r.status_code == 200
            and d.get("count") == len(d.get("records", [])) <= 1
            and all(
                (
                    datetime.fromisoformat(
                        x["timestamp"].replace("Z", "+00:00")
                    ).timestamp()
                    > newest_ts
                    for x in d.get("records", [])
                )
            )
            and ("cutoff" in d)
        ), (
            f"GET /api/history?since=<newest> returns only strictly newer records: {describe(d)}"
        )
        r = httpx.get(
            f"{base}/api/history/field/temps",
            params={"hours": 24, "since": newest},
            timeout=30,
        )
        assert (
            r.status_code == 200
            and "cutoff" in r.json()
            and (r.json().get("count", 99) <= 1)
        ), f"GET /api/history/field/temps?since= works: {describe(r.json())}"
    else:
        pytest.fail(
            f"{'history since= checks'}: {'no records to take a timestamp from'}"
        )
    assert (
        isinstance(h.get("cutoff"), (int, float))
        and abs(h["cutoff"] - (time.time() - 24 * 3600)) < 120
    ), f"history cutoff is the window start (now - hours): {str(h.get('cutoff'))}"
    assert (
        isinstance(h.get("now"), (int, float))
        and abs(h["now"] - time.time()) < 120
        and (abs(h["now"] - h["cutoff"] - 24 * 3600) < 1e-06)
    ), f"history now is the server clock (cutoff + hours): {str(h.get('now'))}"
    if newest and "+" in newest:
        # Pasted unencoded, the '+' of '+00:00' arrives as a space.
        r = httpx.get(f"{base}/api/history?hours=24&since={newest}", timeout=30)
        assert r.status_code == 200, (
            f"since= with an unencoded '+00:00' is accepted: {r.text[:200]}"
        )
    r = httpx.get(f"{base}/api/history?hours=24&since=garbage", timeout=30)
    assert r.status_code == 400, (
        f"GET /api/history?since=garbage -> 400: {r.text[:200]}"
    )
    r = httpx.get(
        f"{base}/static/app.js",
        # Above the 1000-byte gzip minimum, so a missing bypass would show.
        headers={"Accept-Encoding": "gzip", "Range": "bytes=0-4999"},
        timeout=30,
    )
    assert (
        r.status_code == 206
        and "content-encoding" not in r.headers
        and (len(r.content) == 5000)
    ), (
        f"Range requests are not gzipped (Content-Range stays true): {r.status_code} {dict(r.headers)}"
    )
    r = httpx.get(f"{base}/", headers={"Accept-Encoding": "gzip"}, timeout=30)
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip", (
        f"responses are gzipped for clients that accept it: {str(dict(r.headers))}"
    )
    r = httpx.get(f"{base}/text", headers={"Accept-Encoding": "identity"}, timeout=30)
    assert r.status_code == 200 and "content-encoding" not in r.headers, (
        f"no gzip without Accept-Encoding: gzip (tui.py path): {str(dict(r.headers))}"
    )


def test_history_export_requires_password(live_server: str) -> None:
    base: str = live_server
    r: httpx.Response
    # ── Raw history export (password-gated: records embed LAN/public/
    # Tailscale IPs, so an unauthenticated bulk export is not offered) ──
    r = httpx.get(f"{base}/api/history/raw", timeout=30)
    # 403 = password configured and withheld; 503 = no password set up.
    assert r.status_code in (403, 503), (
        f"GET /api/history/raw is gated without a password: status={r.status_code}"
    )
    r = httpx.get(f"{base}/api/history/raw", params={"password": "wrong"}, timeout=30)
    assert r.status_code in (403, 503), (
        f"GET /api/history/raw rejects a wrong password: status={r.status_code}"
    )


def test_record_fields_and_rate_caps(
    live_server: str, record_data: dict[str, Any]
) -> None:
    base: str = live_server
    record: dict[str, Any] = record_data.get("record", {})
    drives_io: list[dict[str, Any]] = []

    if record:
        assert "cpu" in record, "history has cpu"
        assert "memory" in record, "history has memory"
        assert "disk_io" in record, "history has disk_io"
        assert "drives" in record, "history has drives"
        # `ip` is recorded to disk (see /api/history/raw) but never served
        # unauthenticated.
        assert "ip" not in record, "POST record echo strips ip"

        # Verify disk_io stats structure (avg/min/max)
        dio: dict[str, Any] = record.get("disk_io", {})
        key: str
        for key in ("read_mbps", "write_mbps"):
            stats: dict[str, float | None] = dio.get(key, {})
            assert isinstance(stats, dict) and {"avg", "min", "max"} <= stats.keys(), (
                f"disk_io.{key} has avg/min/max"
            )

        # CPU core spread is optional (present only when /api/4/percpu is
        # readable); when present it must be an ordered min<=median<=max.
        if "cpu_cores" in record:
            cc: dict[str, Any] = record["cpu_cores"]
            assert (
                isinstance(cc, dict)
                and {"min", "median", "max"} <= cc.keys()
                and (cc["min"] <= cc["median"] <= cc["max"])
            ), f"history cpu_cores has ordered min<=median<=max: {describe(cc)}"

        # CPU clocks are optional (cpufreq sysfs); when present, ordered and in MHz.
        if "cpu_freq" in record:
            cf: dict[str, Any] | None = record["cpu_freq"]
            assert (
                isinstance(cf, dict)
                and {"min", "median", "avg", "max"} <= cf.keys()
                and (cf["min"] <= cf["median"] <= cf["max"])
                and (cf["min"] <= cf["avg"] <= cf["max"])
                and (cf["min"] > 0)
            ), f"history cpu_freq has ordered min<=median/avg<=max: {describe(cf)}"
        # Per-process history: the key is there exactly when the setting is on
        # (off unless this box's config.json enables it).
        hs: dict[str, Any] = httpx.get(
            f"{base}/api/history/settings", timeout=10
        ).json()
        on: bool = hs.get("processes_enabled") is True
        assert ("processes" in record) == on and (
            not on
            or all(
                (
                    {"pid", "name"} <= r.keys() and None not in r.values()
                    for r in record["processes"]
                )
            )
        ), f"history processes present iff enabled (enabled={on}); rows sparse"

        # Verify per-drive stats structure
        drives_io = dio.get("drives", [])
        d: dict[str, Any]
        for d in drives_io:
            name: str = d.get("name", "?")
            for key in ("read_mbps", "write_mbps"):
                stats = d.get(key, {})
                assert (
                    isinstance(stats, dict) and {"avg", "min", "max"} <= stats.keys()
                ), f"disk_io.drives[{name}].{key} has avg/min/max"
        assert dio["accounting_basis"] == "whole_devices_v1"
        assert isinstance(dio["issues"], list)
        assert all("id" in d and "device" in d for d in drives_io)

        # Served rates obey the configured caps (the box's config.json may
        # set its own; defaults otherwise).
        cfg: dict[str, Any] = httpx.get(f"{base}/config.json", timeout=10).json()
        configured_limits: Any = cfg.get("limits")
        lims: dict[str, Any] = (
            configured_limits if isinstance(configured_limits, dict) else {}
        )

        def cap_of(key: str, default: float) -> float:
            # The server's _cfg_num rules: a number in [1, 1e9], else default.
            v: Any = lims.get(key, default)
            ok_: bool = (
                isinstance(v, (int, float))
                and not isinstance(v, bool)
                and 1 <= v <= 1e9
            )
            return float(v) if ok_ else default

        dio_cap: float = cap_of("disk_io_mbps", 15000.0)
        first_hist: dict[str, Any] = (
            httpx.get(f"{base}/api/history?hours=24", timeout=30).json().get("records")
            or [{}]
        )[0]

        def within(stats: object, cap: float) -> bool:
            return isinstance(stats, dict) and all(
                v is None or (isinstance(v, (int, float)) and 0 <= v <= cap)
                for v in stats.values()
            )

        label: str
        rec_: dict[str, Any]
        for label, rec_ in (("echo", record), ("history", first_hist)):
            net: dict[str, Any] = rec_.get("network", {})
            dio_: dict[str, Any] = rec_.get("disk_io", {})

            def nonneg(stats: object) -> bool:
                return isinstance(stats, dict) and all(
                    v is None or (isinstance(v, (int, float)) and v >= 0)
                    for v in stats.values()
                )

            # Each drive is capped; totals are uncapped sums (non-negative).
            assert (
                all((nonneg(net.get(k)) for k in ("in_mbps", "out_mbps") if k in net))
                and all(
                    (
                        nonneg(dio_.get(k))
                        for k in ("read_mbps", "write_mbps")
                        if k in dio_
                    )
                )
                and all(
                    (
                        within(d.get(k), dio_cap)
                        for d in dio_.get("drives", [])
                        for k in ("read_mbps", "write_mbps")
                        if k in d
                    )
                )
            ), (
                f"{label} record: drives within limits (disk<={dio_cap}), totals non-negative: {describe({'network': net, 'disk_io': dio_})}"
            )
    else:
        pytest.fail("history record returned data")


def test_live_history_consistency(
    live_server: str, record_data: dict[str, Any]
) -> None:
    """The public snapshot and recorder use the same accounting/identity layer.

    Values are collected at different times, so compare topology and contracts,
    not rates or their order of magnitude on a busy CI worker.
    """
    response = httpx.get(f"{live_server}/api/disk-io", timeout=10)
    assert response.status_code == 200
    live = response.json()
    recorded = record_data["record"]["disk_io"]
    assert (
        live["accounting_basis"] == recorded["accounting_basis"] == "whole_devices_v1"
    )
    assert {d["id"] for d in live["drives"]} == {d["id"] for d in recorded["drives"]}
    for direction in ("read", "write"):
        key = f"{direction}_mbps"
        if live[f"{direction}_complete"]:
            assert live[key] == sum(d[key] for d in live["drives"])
        else:
            assert live[key] is None
        assert recorded[key]["avg"] is None or recorded[key]["avg"] >= 0

    response = httpx.get(f"{live_server}/api/network-io", timeout=10)
    assert response.status_code == 200
    live = response.json()
    recorded = record_data["record"]["network"]
    assert (
        live["accounting_basis"]
        == recorded["accounting_basis"]
        == "physical_interfaces_v1"
    )
    counted = [i for i in live["interfaces"] if i["counted"]]
    assert {i["interface"] for i in counted} == {
        i["interface"] for i in recorded["interfaces"] if i["counted"]
    }
    assert all(i["interface"] != "lo" for i in live["interfaces"])
    for direction in ("in", "out"):
        key = f"{direction}_mbps"
        if live[f"{direction}_complete"]:
            assert live[key] == sum(i[key] for i in counted)
        else:
            assert live[key] is None
        assert recorded[key]["avg"] is None or recorded[key]["avg"] >= 0
