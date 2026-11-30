"""Every color comes from a style.css variable, so a theme (themes/*.css) that
overrides the variables restyles the whole page."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.support import ROOT

STYLE: Path = ROOT / "static" / "style.css"
# Set inline by cards.js at runtime, not in :root.
RUNTIME_VARS: frozenset[str] = frozenset({"--grid-columns"})
COLOR_LITERAL: re.Pattern[str] = re.compile(
    r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(", re.I
)


def strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def root_and_rest(css: str) -> tuple[str, str]:
    """The first :root block's body, and everything after it."""
    match: re.Match[str] | None = re.search(r":root\s*\{(.*?)\}", css, re.S)
    assert match is not None, "no :root block"
    return match.group(1), css[match.end() :]


def defined_vars() -> set[str]:
    root, _ = root_and_rest(strip_comments(STYLE.read_text()))
    return set(re.findall(r"(--[\w-]+)\s*:", root))


def theme_files() -> list[Path]:
    return sorted((ROOT / "themes").glob("*.css"))


def test_no_color_literals_outside_root() -> None:
    _, rest = root_and_rest(strip_comments(STYLE.read_text()))
    found: list[str] = [
        line.strip() for line in rest.splitlines() if COLOR_LITERAL.search(line)
    ]
    assert not found, f"use a :root variable instead: {found}"


def test_used_vars_are_defined() -> None:
    defined: set[str] = defined_vars()
    assert {"--bg-body", "--font-family", "--chart-font-size"} <= defined
    sources: list[Path] = [STYLE, *theme_files()]
    undefined: dict[str, set[str]] = {}
    path: Path
    for path in sources:
        used: set[str] = set(re.findall(r"var\(\s*(--[\w-]+)", path.read_text()))
        # A theme may use variables it defines itself (classic's bevels).
        own: set[str] = set(re.findall(r"(--[\w-]+)\s*:", path.read_text()))
        missing: set[str] = used - defined - own - RUNTIME_VARS
        if missing:
            undefined[path.name] = missing
    for path in sorted((ROOT / "static").glob("*.js")):
        if path.name == "chart.umd.min.js":
            continue
        read: set[str] = set(
            re.findall(r"getCss(?:Color|Number)\('(--[\w-]+)'\)", path.read_text())
        )
        if read - defined:
            undefined[path.name] = read - defined
    assert not undefined, undefined


def test_themes_override_known_vars() -> None:
    """A misspelled variable in a theme silently does nothing."""
    defined: set[str] = defined_vars()
    assert {p.stem for p in theme_files()} >= {"light", "classic"}
    path: Path
    for path in theme_files():
        root, _ = root_and_rest(strip_comments(path.read_text()))
        unknown: set[str] = {
            v
            for v in re.findall(r"(--[\w-]+)\s*:", root)
            if v not in defined and not v.startswith("--bevel-")
        }
        assert not unknown, f"{path.name}: {unknown}"


def test_severity_colours_win_on_hw_rows() -> None:
    """`.hw-row` sets a grey colour after `.text-error`/`.text-warning`; the
    alarms card's red and orange rows need rules that outrank it."""
    css: str = strip_comments(STYLE.read_text())
    base: int = css.index(".hw-row {")
    cls: str
    for cls in ("text-error", "text-warning"):
        match: re.Match[str] | None = re.search(
            rf"\.hw-row\.{cls}\s*\{{[^}}]*color:", css
        )
        assert match is not None and match.start() > base, cls


def test_no_hex_alpha_concatenation() -> None:
    """`color + '20'` breaks on a theme color that isn't #rrggbb; use withAlpha."""
    path: Path
    for path in sorted((ROOT / "static").glob("*.js")):
        if path.name == "chart.umd.min.js":
            continue
        hits: list[str] = re.findall(r"\+\s*'[0-9a-fA-F]{2}'", path.read_text())
        assert not hits, f"{path.name}: {hits}"


def hex_luminance(color: str) -> float:
    digits = color.removeprefix("#")
    if len(digits) == 3:
        digits = "".join(c * 2 for c in digits)
    channels = [int(digits[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))


def test_print_scales_get_darker_as_values_grow() -> None:
    root, _ = root_and_rest(strip_comments((ROOT / "themes/print.css").read_text()))
    values = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", root))
    for names in (
        ["--scale-low", "--scale-mid", "--scale-high"],
        [f"--scale-mem-{i}" for i in range(8)],
    ):
        lightness = [hex_luminance(values[name]) for name in names]
        assert all(a > b for a, b in zip(lightness, lightness[1:])), lightness


@pytest.mark.parametrize("path", [STYLE, *theme_files()], ids=lambda p: p.stem)
def test_small_text_and_numeric_scales_are_readable(path: Path) -> None:
    """Scale stops are also small process-table text, not just decorative bars.

    Check contrast on the flat card surface. Browser checks verify that status
    states remain visually distinct, not their full contrast over every tint.
    """
    base, _ = root_and_rest(strip_comments(STYLE.read_text()))
    override, _ = root_and_rest(strip_comments(path.read_text()))
    values = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", base + override))
    keys = {
        "--text-primary",
        "--text-secondary",
        "--text-muted",
        "--text-dim",
        "--text-faint",
    }
    keys |= {key for key in values if key.startswith("--scale-")}
    keys |= {
        "--color-success",
        "--color-error",
        "--color-error-light",
        "--color-warning",
    }
    background = hex_luminance(values["--bg-card"])
    for key in sorted(keys):
        foreground = hex_luminance(values[key])
        ratio = (max(foreground, background) + 0.05) / (
            min(foreground, background) + 0.05
        )
        assert ratio >= 4.5, f"{path.name} {key}: {ratio:.2f}:1 on --bg-card"
