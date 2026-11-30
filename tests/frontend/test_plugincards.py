"""Run the plugin card browser checks (tests/frontend/plugincards.js) in Node."""

from __future__ import annotations

import subprocess
from pathlib import Path


def test_plugin_cards(node: str) -> None:
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [node, str(Path(__file__).with_name("plugincards.js"))],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
