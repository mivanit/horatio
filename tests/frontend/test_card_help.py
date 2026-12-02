"""Built-in cards have CARD_HELP or an .info-icon title. Plugin Info is optional;
its availability and updates are covered by plugincards.js and the browser test."""

from __future__ import annotations

import re

from tests.support import ROOT


def test_builtin_cards_have_help() -> None:
    page: str = (ROOT / "index.html").read_text()
    cards_js: str = (ROOT / "static" / "cards.js").read_text()
    block = re.search(r"const CARD_HELP = \{(.*?)\n\};", cards_js, re.S)
    assert block, "CARD_HELP not found in static/cards.js"
    helped: set[str] = set(re.findall(r"^\s*'?([\w-]+)'?\s*:", block.group(1), re.M))
    # Split the page at each card so an .info-icon counts only for its own card.
    parts: list[str] = re.split(r'(?=<div class="card[^"]*"[^>]*data-card-id=")', page)
    missing: list[str] = []
    for part in parts:
        match = re.match(r'<div class="card[^"]*"[^>]*data-card-id="([^"]+)"', part)
        if match and match.group(1) not in helped and 'class="info-icon"' not in part:
            missing.append(match.group(1))
    assert not missing, f"cards with no ⓘ text: {missing}"
