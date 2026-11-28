"""Release guards operate only on disposable repositories."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.installers.test_update import Repos
from tests.support import ROOT


@pytest.mark.parametrize(
    "case", ["branch", "detached", "dirty", "older", "same", "valid"]
)
def test_release_preconditions(tmp_path: Path, case: str) -> None:
    repos = Repos(tmp_path)
    repo = repos.upstream
    for name, content in {
        "Makefile": (ROOT / "Makefile").read_text(),
        "VERSION": "0.3.0\n",
        "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n- A change.\n",
    }.items():
        (repo / name).write_text(content)
    repos.git(repo, "add", ".")
    repos.git(repo, "commit", "-qm", "Initial")
    original = repos.git(repo, "rev-parse", "HEAD")
    if case == "branch":
        repos.git(repo, "checkout", "-qb", "feature")
    elif case == "detached":
        repos.git(repo, "checkout", "--detach", "-q")
    elif case == "dirty":
        (repo / "unrelated").write_text("unfinished\n")
    version = {"older": "0.2.9", "same": "0.3.0"}.get(case, "0.4.0")
    result = subprocess.run(
        ["make", "release", f"V={version}"],
        cwd=repo,
        env=repos.env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if case == "valid":
        assert result.returncode == 0, result.stderr
        assert (repo / "VERSION").read_text() == "0.4.0\n"
        assert repos.git(repo, "rev-parse", "v0.4.0^{commit}") == repos.git(
            repo, "rev-parse", "HEAD"
        )
        assert "git push --atomic origin main v0.4.0" in result.stdout
    else:
        assert result.returncode != 0
        assert repos.git(repo, "rev-parse", "HEAD") == original
        assert repos.git(repo, "tag") == ""
        assert (repo / "VERSION").read_text() == "0.3.0\n"
        assert "## [0.4.0]" not in (repo / "CHANGELOG.md").read_text()
