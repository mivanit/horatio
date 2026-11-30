"""Every card's ⓘ has something to say: a CARD_HELP entry in static/cards.js or
an .info-icon title in its own markup. Plugin cards carry their own (data-help)."""

from __future__ import annotations

import re

from tests.support import ROOT


def test_every_card_has_help() -> None:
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
    plugin_js: str = (ROOT / "static" / "plugincards.js").read_text()
    assert "el.dataset.help =" in plugin_js, "plugin cards describe their script"
