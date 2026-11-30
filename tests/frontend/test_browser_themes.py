"""Real-browser checks: enabled in CI, opt-in locally; see themes/README.md."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from tests.support import ROOT


def test_browser_themes(node: str, tmp_path: Path) -> None:
    browser_name = os.environ.get("HORATIO_BROWSER")
    if not browser_name:
        pytest.skip(
            "set HORATIO_BROWSER to a Chromium executable for rendered theme checks"
        )
    browser = shutil.which(browser_name)
    assert browser, f"HORATIO_BROWSER is not executable: {browser_name}"
    # A test never downloads dependencies. Use the installer's already pinned
    # Chart.js, or an explicitly supplied local copy, and verify its digest.
    chartjs = Path(os.environ.get("HORATIO_CHARTJS", ROOT / "static/chart.umd.min.js"))
    assert chartjs.is_file(), (
        "provide pinned Chart.js via HORATIO_CHARTJS (see themes/README.md)"
    )
    pin = (ROOT / "scripts/chartjs-pin.sh").read_text()
    digest = re.search(r'CHARTJS_SHA256="([a-f0-9]+)"', pin)
    assert digest is not None
    assert hashlib.sha256(chartjs.read_bytes()).hexdigest() == digest.group(1), (
        "Chart.js does not match scripts/chartjs-pin.sh"
    )
    site = tmp_path / "site"
    build = subprocess.run(
        [str(ROOT / "docs/build-demo.sh"), str(site)],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "HORATIO_DEMO_SKIP_CHARTJS": "1"},
    )
    assert build.returncode == 0, build.stdout + build.stderr
    shutil.copyfile(chartjs, site / "static/chart.umd.min.js")
    artifacts = tmp_path / "screenshots"
    # A process group also contains Chromium's children, so a failed launch or
    # timeout cannot leave a browser or loopback server running after pytest.
    process = subprocess.Popen(
        [
            node,
            str(Path(__file__).with_name("browser_themes.js")),
            str(site),
            browser,
            str(artifacts),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        # About 45 s when warm, plus up to 60 s for a cold browser's first answer.
        output, _ = process.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        pytest.fail(f"Browser theme check timed out. Artifacts: {artifacts}\n{output}")
    assert process.returncode == 0, f"Artifacts: {artifacts}\n{output}"
    print(f"{output}\nTheme screenshots: {artifacts}")
