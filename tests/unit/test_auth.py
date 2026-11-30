from __future__ import annotations

import asyncio
import os
import stat
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from starlette.requests import Request


def test_auth_throttle_unit() -> None:
    """_verify_password_throttled under a concurrent burst: the lockout counts
    attempts before the KDF, so only AUTH_MAX_FAILS guesses reach it, one at a
    time, and the rest get 429 at once."""
    from horatio import core

    running: dict[str, int] = {"now": 0, "max": 0, "calls": 0}

    def slow_wrong(password: str) -> bool:
        running["now"] += 1
        running["calls"] += 1
        running["max"] = max(running["max"], running["now"])
        time.sleep(0.05)
        running["now"] -= 1
        return password == "right"

    core._auth_failures.clear()
    req: Request = Request({"type": "http", "client": ("198.51.100.7", 12345)})

    async def burst() -> list[core.Response | None]:
        return await asyncio.gather(
            *(core._verify_password_throttled(req, "wrong") for _ in range(20))
        )

    try:
        with patch.object(core, "_verify_password", slow_wrong):
            replies: list[core.Response | None] = asyncio.run(burst())
            assert all(reply is not None for reply in replies)
            codes: list[int] = sorted(r.status_code for r in replies if r is not None)
            n: int = core.AUTH_MAX_FAILS
            assert (
                codes == [403] * n + [429] * (20 - n)
                and running["calls"] == n
                and (running["max"] == 1)
            ), (
                f"20 concurrent wrong guesses: {n} checked (one at a time), the rest locked out: codes={codes} kdf_calls={running['calls']} max_concurrent={running['max']}"
            )
            core._auth_failures.clear()
            ok_resp: core.Response | None = asyncio.run(
                core._verify_password_throttled(req, "right")
            )
            assert ok_resp is None and "198.51.100.7" not in core._auth_failures, (
                "a correct password passes and clears the streak"
            )
    finally:
        core._auth_failures.clear()


def test_saved_password_is_private_from_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hash file is created owner-only, not written first and restricted
    afterwards, and replaces an older, wider-open file in one step."""
    from horatio import core

    folder = tmp_path / "secret"
    folder.mkdir()
    path = folder / ".password"
    monkeypatch.setattr(core, "PASSWORD_FILE", path)
    path.write_text("old\n")
    path.chmod(0o644)
    real_open = os.open
    modes: list[int] = []

    def watch(name: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if flags & os.O_CREAT:
            modes.append(mode)
        return real_open(name, flags, mode, **kwargs)

    with patch.object(core.os, "open", watch):
        core._save_password("secret")
    assert modes == [0o600], "the file must be created owner-only"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert core._verify_password("secret") and not core._verify_password("old")
    assert [p.name for p in folder.iterdir()] == [".password"], "no temp file left"


def test_a_failed_open_closes_the_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If wrapping the new file's descriptor fails, the descriptor is closed and
    the temporary file removed, rather than left open until the process exits."""
    from horatio import core

    closed: list[int] = []
    real_close = os.close

    def broken(descriptor: int, mode: str) -> Any:
        raise MemoryError("no buffer")

    def track(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    monkeypatch.setattr(core.os, "fdopen", broken)
    monkeypatch.setattr(core.os, "close", track)
    folder = tmp_path / "write"
    folder.mkdir()
    with pytest.raises(MemoryError):
        core._atomic_write(folder / "file", b"data")
    assert len(closed) == 1
    assert list(folder.iterdir()) == []
