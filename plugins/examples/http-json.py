"""Horatio plugin: fetch a JSON document over HTTP and show chosen values as one card.

Standard library only. Config example:

    {"id": "nas", "plugin": "examples/http-json.py", "title": "NAS", "interval": 30,
     "options": {
       "url": "http://nas.lan:8080/api/status",
       "token_file": "nas.token",
       "values": [
         {"key": "queue", "path": "queue.depth", "label": "Queue", "unit": "jobs",
          "warning": 10, "critical": 50},
         {"key": "disk", "path": "disks.0.used_percent", "label": "Disk", "unit": "%",
          "max": 100, "warning": 80, "critical": 90},
         {"key": "rx", "path": "net.rx_mbps", "label": "In", "unit": "MB/s", "chart": "Network"},
         {"key": "tx", "path": "net.tx_mbps", "label": "Out", "unit": "MB/s", "chart": "Network"},
         {"path": "version", "label": "Version"}
       ]}}

Options:
- url: the document to fetch (required).
- headers: extra request headers (public, like the rest of config.json).
- token_file: a file in plugins/ holding a token, sent as "Authorization: Bearer".
- insecure: true skips the TLS certificate check.
- timeout: seconds for the request (default 5; keep it below the entry's timeout).
- card, title: the card's id (default "main") and title (default: the entry's title).
- values: what to show. path is dotted, with numbers indexing lists (a.b.0.c).
  A number with "max" is a meter; numbers sharing a "chart" name are traces of
  one chart; other numbers are stats; text and true/false become rows.
  "warning"/"critical" are limits this script checks itself: the card takes the
  worst level and the summary names why. "below": true means low is bad.

Never prints the token, the URL's path or query, or a traceback: stdout and
stderr are shown in Horatio's API to anyone who can open the dashboard.
"""

from __future__ import annotations

import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

LEVEL_RANK = {"ok": 0, "warning": 1, "critical": 2}


def emit(doc: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(doc) + "\n")


def lookup(doc: Any, path: str) -> Any:
    """The value at a dotted path, or None when any step is missing."""
    node: Any = doc
    for part in path.split(".") if path else []:
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


def fetch(options: dict[str, Any]) -> Any:
    url: str = options["url"]
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "horatio-plugin",
    }
    headers.update({str(k): str(v) for k, v in (options.get("headers") or {}).items()})
    token_file: str | None = options.get("token_file")
    if token_file:
        with open(token_file, encoding="utf-8") as f:
            headers["Authorization"] = "Bearer " + f.read().strip()
    context: ssl.SSLContext | None = None
    if options.get("insecure"):
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(
        request, timeout=float(options.get("timeout", 5)), context=context
    ) as response:
        return json.loads(response.read().decode("utf-8"))


def series_key(spec: dict[str, Any], path: str, taken: dict[str, Any]) -> str:
    """The spec's key, else one made from the path: Horatio's series names
    start with a letter or digit (HAL's "_links", "@count" do not) and fit in
    32 characters, and paths cut to 32 can collide, so a repeat gets _2, _3."""
    key: str = str(
        spec.get("key") or re.sub(r"[^A-Za-z0-9_.-]", "_", path).lstrip("_.-") or "v"
    )[:32]
    base: str = key
    n: int = 2
    while key in taken:
        key = f"{base[: 32 - len(str(n)) - 1]}_{n}"
        n += 1
    return key


def judge(
    spec: dict[str, Any], value: float, label: str, unit: str
) -> tuple[str, str | None]:
    below: bool = bool(spec.get("below"))
    for level in ("critical", "warning"):
        limit: Any = spec.get(level)
        if isinstance(limit, (int, float)) and not isinstance(limit, bool):
            if (value <= limit) if below else (value >= limit):
                sign: str = "≤" if below else "≥"
                shown: str = f"{value:g}{' ' + unit if unit else ''}"
                return level, f"{label} {shown} {sign} {limit:g}"
    return "ok", None


def build(options: dict[str, Any], doc: Any) -> dict[str, Any]:
    series: dict[str, Any] = {}
    stats: list[dict[str, Any]] = []
    meters: list[dict[str, Any]] = []
    charts: dict[str, list[str]] = {}
    rows: list[dict[str, Any]] = []
    level: str = "ok"
    causes: list[str] = []
    for i, spec in enumerate(options.get("values") or []):
        path: str = str(spec.get("path", ""))
        label: str = str(spec.get("label") or path or f"value {i}")
        unit: str = str(spec.get("unit") or "")
        raw: Any = lookup(doc, path)
        if isinstance(raw, (str, bool)):
            text: str = raw if isinstance(raw, str) else ("yes" if raw else "no")
            rows.append({"label": label, "text": text})
            continue
        key: str = series_key(spec, path, series)
        value: float | None = (
            raw
            if isinstance(raw, (int, float)) and raw == raw and abs(raw) <= 1e15
            else None
        )
        series[key] = {"value": value, "label": label, "unit": unit}
        if value is not None:
            found, cause = judge(spec, value, label, unit)
            if LEVEL_RANK[found] > LEVEL_RANK[level]:
                level = found
            if cause:
                causes.append(cause)
        else:
            causes.append(f"{label} missing")
        if spec.get("chart"):
            charts.setdefault(str(spec["chart"]), []).append(key)
        elif spec.get("max") is not None:
            meters.append({"type": "meter", "series": key, "max": spec["max"]})
        else:
            stats.append({"type": "stat", "series": key})
    widgets: list[dict[str, Any]] = [*stats, *meters]
    for title, keys in charts.items():
        widgets.append({"type": "chart", "title": title, "series": keys[:8]})
    if rows:
        widgets.append({"type": "rows", "rows": rows})
    card: dict[str, Any] = {
        "id": options.get("card", "main"),
        "level": level,
        "series": series,
        "widgets": widgets,
    }
    title: Any = options.get("title")
    if title:
        card["title"] = title
    if causes:
        card["summary"] = "; ".join(causes)[:120]
    return card


def main() -> None:
    request: dict[str, Any] = json.loads(sys.stdin.read() or "{}")
    options: dict[str, Any] = request.get("options") or {}
    url: Any = options.get("url")
    if not isinstance(url, str) or not url:
        emit({"schema": 1, "error": "options.url is required"})
        return
    # Only the host is ever printed: a path or query can carry a token.
    host: str = urllib.parse.urlsplit(url).hostname or "the server"
    try:
        doc: Any = fetch(options)
    except urllib.error.HTTPError as e:
        emit({"schema": 1, "error": f"{host} answered HTTP {e.code}"})
        return
    except OSError as e:
        reason: Any = getattr(e, "reason", None)
        why: str = (
            type(reason).__name__
            if isinstance(reason, BaseException)
            else type(e).__name__
        )
        emit({"schema": 1, "error": f"cannot reach {host}: {why}"})
        return
    except ValueError:
        emit({"schema": 1, "error": f"{host} did not answer with JSON"})
        return
    emit({"schema": 1, "cards": [build(options, doc)]})


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never a traceback: it could show a header or the URL
        emit({"schema": 1, "error": f"http-json.py failed: {type(e).__name__}"})
