"""Run the script load-order check (tests/frontend/load_order.js) in Node."""

from __future__ import annotations

import subprocess
from pathlib import Path


def test_scripts_load_in_order(node: str) -> None:
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [node, str(Path(__file__).with_name("load_order.js"))],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
