"""Per-process views: /proc readers, command-line redaction, the process table,
and the pidstat (disk) and nethogs (network) captures with their endpoints.

May import: core.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path
from typing import (
    Any,
    Final,
)

import httpx
from fastapi import APIRouter
from fastapi.responses import Response

from horatio import core

router: APIRouter = APIRouter()

# Lock to prevent concurrent nethogs captures
_nethogs_lock: asyncio.Lock = asyncio.Lock()

# Lock to prevent concurrent disk captures
_disk_lock: asyncio.Lock = asyncio.Lock()


def _sanitize_process_argv(argv: list[str]) -> dict[str, str]:
    """Expose an executable and a known script/module position, never option
    operands or inline code. Unknown interpreter flags keep the executable
    alone: guessing the first non-flag can publish a password or a -c/-e body.
    """
    exe: str = argv[0]
    exe_name: str = Path(exe).name
    executable: dict[str, str] = {"name": exe_name, "path": exe}
    args: list[str] = argv[1:]

    def script(path: str) -> dict[str, str]:
        return (
            executable
            if path == "-"
            else {"name": Path(path).name, "path": f"{exe} {path}"}
        )

    if re.fullmatch(r"(?:pythonw?|pypy)(?:\d+(?:\.\d+)*)?t?", exe_name.lower()):
        i: int = 0
        while i < len(args):
            arg: str = args[i]
            if arg == "--":
                return script(args[i + 1]) if i + 1 < len(args) else executable
            if arg == "-m":
                module: str = args[i + 1] if i + 1 < len(args) else ""
                if module and all(part.isidentifier() for part in module.split(".")):
                    return {"name": module, "path": f"{exe} -m {module}"}
                return executable
            if not arg.startswith("-"):
                return script(arg)
            if arg in {
                "-b",
                "-bb",
                "-B",
                "-d",
                "-E",
                "-i",
                "-I",
                "-O",
                "-OO",
                "-P",
                "-q",
                "-R",
                "-s",
                "-S",
                "-u",
                "-v",
                "-vv",
                "-x",
            }:
                i += 1
            elif arg in {"-W", "-X", "--check-hash-based-pycs"}:
                i += 2  # their operands are not scripts (and can contain secrets)
            elif arg.startswith(("-W", "-X")) and len(arg) > 2:
                i += 1
            else:
                return executable  # includes -c, stdin, and unknown options
        return executable

    interpreter: re.Match[str] | None = re.fullmatch(
        r"(node|nodejs|ruby|perl|php)(?:\.?\d+(?:\.\d+)*)?", exe_name.lower()
    )
    if interpreter:
        kind: str = interpreter.group(1)
        harmless_flags: set[str] = {
            "node": {"--no-warnings", "--trace-warnings", "--enable-source-maps"},
            "nodejs": {"--no-warnings", "--trace-warnings", "--enable-source-maps"},
            "ruby": {"-w", "-W0", "-W1", "-W2", "--disable-gems"},
            "perl": {"-w", "-W", "-T", "-t"},
            "php": {"-n", "-q"},
        }[kind]
        for i, arg in enumerate(args):
            if arg == "--" or (kind == "php" and arg == "-f"):
                return script(args[i + 1]) if i + 1 < len(args) else executable
            if not arg.startswith("-"):
                return script(arg)
            if arg not in harmless_flags:
                return executable  # includes eval/print code and option operands
    return executable


def get_sanitized_process_info(
    pid: int, fallback_name: str = "unknown", fallback_path: str = ""
) -> dict[str, str]:
    """
    Get sanitized process info from /proc/<pid>/cmdline.
    Returns {"name": "...", "path": "..."} with sensitive args stripped.

    Rules:
    - Always include executable path
    - For python -m module: include module name
    - For interpreter + script: include script path
    - Never include other arguments (may contain passwords, tokens, etc.)
    """
    # PID 0 has no cmdline; nethogs uses it for traffic it could not tie to a
    # process ("unknown TCP/0/0"), so it is not the kernel's.
    if pid == 0:
        return {"name": "unattributed", "path": ""}

    e: OSError | IndexError | ValueError
    try:
        cmdline_raw: str = Path(f"/proc/{pid}/cmdline").read_text()
        # Keep empty operands: dropping the value in `-W '' -c code` shifts
        # -c into the warning option and makes its code look like a script. Strip
        # every trailing NUL: setproctitle (celery, postgres) writes its title,
        # often the full command line, over argv and pads the rest with NULs, so
        # one NUL less would leave empty "arguments" and skip the split below.
        cmdline: list[str] = cmdline_raw.rstrip("\0").split("\0") if cmdline_raw else []

        # Fallback: if only 1 element with spaces, it's space-separated (e.g., Firefox snap)
        if len(cmdline) == 1 and " " in cmdline[0]:
            cmdline = cmdline[0].split()

        if not cmdline:
            core.logger.debug("PID %d: cmdline empty", pid)
            return {"name": fallback_name, "path": fallback_path}

        return _sanitize_process_argv(cmdline)

    except (OSError, PermissionError, FileNotFoundError, IndexError, ValueError) as e:
        # ValueError covers UnicodeDecodeError: an argv with non-UTF-8 bytes is
        # one process's problem, not the whole process list's.
        core.logger.debug("PID %d cmdline read failed: %s", pid, e)
        return {"name": fallback_name, "path": fallback_path}


_CLK_TCK: Final[int] = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _read_boot_time() -> int | None:
    """Boot time (epoch s) from /proc/stat ``btime``; None off Linux."""
    try:
        return next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text().splitlines()
            if line.startswith("btime ")
        )
    except (OSError, ValueError, IndexError, StopIteration):
        return None


# Constant for the life of the process: read once, not per process row.
_BOOT_TIME: Final[int | None] = _read_boot_time()


def _proc_parent_and_start(pid: int) -> tuple[int | None, float | None]:
    """(ppid, create_time epoch s) from /proc/<pid>/stat, (None, None) when gone.

    Lets a pid be tied to a process tree after the fact (e.g. which coding agent
    launched it): pids are recycled, so the start time disambiguates. Field 22 is
    the start in clock ticks since boot, added to ``_BOOT_TIME``.
    """
    try:
        stat: str = Path(f"/proc/{pid}/stat").read_text()
        # The comm field is in parentheses and may itself contain spaces/parens.
        fields: list[str] = stat[stat.rindex(")") + 2 :].split()
        ppid: int = int(fields[1])
        start_ticks: int = int(fields[19])
        create_time: float | None = (
            round(_BOOT_TIME + start_ticks / _CLK_TCK, 2)
            if _BOOT_TIME is not None
            else None
        )
        return ppid, create_time
    except (OSError, ValueError, IndexError):
        return None, None


def build_process_records(
    processes: list[Any], gpu_processes: list[dict[str, Any]], count: int
) -> list[dict[str, Any]]:
    """The per-process slice of a history record (sync: reads /proc for names).

    Keeps the top ``count`` processes by CPU and the top ``count`` by RSS (the
    union, so between ``count`` and ``2*count`` rows) plus every process holding
    GPU memory, with the sum of its memory over the GPUs it uses and their
    indices. A GPU process missing from Glances' list (another pid namespace)
    still gets a row, with its CPU/RSS unknown. Names are the sanitized display
    name (executable / module / script, never the arguments), like /api/processlist.
    ``ppid`` and ``create_time`` (epoch seconds) come from /proc so a row can be
    attributed to a process tree later. Disk rates come from Glances' cumulative
    ``io_counters`` over its own refresh interval; ``gpu_util_percent`` is the
    SM utilization summed over the GPUs the process uses (nvidia-smi pmon), left
    out when the driver had no sample. Rows are sparse: a key whose
    value is unknown (None) or a rate that is zero is left out, so a row carries
    only ``pid`` and ``name`` for sure. Sorted by CPU, GPU-only rows last.
    """
    gpu_by_pid: dict[int, dict[str, Any]] = {}
    g: dict[str, Any]
    for g in gpu_processes:
        pid: Any = g.get("pid")
        if not isinstance(pid, int):
            continue
        slot: dict[str, Any] = gpu_by_pid.setdefault(
            pid, {"mem": 0.0, "util": None, "gpus": set(), "name": g.get("name")}
        )
        slot["mem"] += core._num(g.get("gpu_memory_mib")) or 0.0
        util: float | None = core._num(g.get("gpu_util_percent"))
        if util is not None:  # summed over the GPUs it runs on (like CPU over cores)
            slot["util"] = (slot["util"] or 0.0) + util
        if isinstance(g.get("gpu_index"), int):
            slot["gpus"].add(g["gpu_index"])

    valid: list[dict[str, Any]] = [
        p
        for p in processes
        if isinstance(p, dict)
        and isinstance(p.get("pid"), int)
        and not isinstance(p["pid"], bool)
    ]

    def cpu(p: dict[str, Any]) -> float:
        return core._num(p.get("cpu_percent")) or 0.0

    def rss_bytes(p: dict[str, Any]) -> float | None:
        info: Any = p.get("memory_info")
        return core._num(info.get("rss")) if isinstance(info, dict) else None

    def rss(p: dict[str, Any]) -> float:
        return rss_bytes(p) or 0.0

    def disk_kbps(p: dict[str, Any]) -> tuple[float | None, float | None]:
        # Glances: io_counters = [read, write, read_old, write_old, io_tag] cumulative
        # bytes, io_tag 1 when readable; the rate is over time_since_update.
        io: Any = p.get("io_counters")
        dt: float | None = core._num(p.get("time_since_update"))
        if not (isinstance(io, list) and len(io) >= 5 and io[4] == 1 and dt):
            return None, None
        read: float | None
        write: float | None
        read_old: float | None
        write_old: float | None
        read, write, read_old, write_old = (core._num(x) for x in io[:4])
        if read is None or write is None or read_old is None or write_old is None:
            return None, None
        return (read - read_old) / dt / 1024, (write - write_old) / dt / 1024

    def sparse(row: dict[str, Any], rates: tuple[str, ...] = ()) -> dict[str, Any]:
        # Drop unknowns, and the rate keys when zero or negative (counter reset).
        return {
            k: v
            for k, v in row.items()
            if v is not None
            and not (k in rates and isinstance(v, (int, float)) and v <= 0)
        }

    chosen: dict[int, dict[str, Any]] = {}
    p: dict[str, Any]
    for p in sorted(valid, key=cpu, reverse=True)[:count]:
        chosen.setdefault(p["pid"], p)
    for p in sorted(valid, key=rss, reverse=True)[:count]:
        chosen.setdefault(p["pid"], p)
    for p in valid:
        if p["pid"] in gpu_by_pid:
            chosen.setdefault(p["pid"], p)

    rows: list[dict[str, Any]] = []
    for pid, p in chosen.items():
        info: dict[str, str] = get_sanitized_process_info(
            pid, str(p.get("name") or "unknown")
        )
        ppid: int | None
        create_time: float | None
        ppid, create_time = _proc_parent_and_start(pid)
        rd: float | None
        wr: float | None
        rd, wr = disk_kbps(p)
        memory_bytes: float | None = rss_bytes(p)
        row: dict[str, Any] = {
            "pid": pid,
            "ppid": ppid,
            "create_time": create_time,
            "name": info["name"],
            "user": p.get("username"),
            "status": p.get("status"),
            "cpu_percent": core._round(p.get("cpu_percent"), 1),
            "rss_mb": core._round(memory_bytes / (1024**2), 1)
            if memory_bytes is not None
            else None,
            "threads": p.get("num_threads")
            if isinstance(p.get("num_threads"), int)
            else None,
            "disk_read_kbps": core._round(rd, 1),
            "disk_write_kbps": core._round(wr, 1),
        }
        gpu: dict[str, Any] | None = gpu_by_pid.get(pid)
        if gpu and gpu["mem"] > 0:
            row["gpu_mem_mib"] = round(gpu["mem"], 1)
            row["gpus"] = sorted(gpu["gpus"])
            if gpu["util"]:
                row["gpu_util_percent"] = round(gpu["util"], 1)
        rows.append(sparse(row, ("disk_read_kbps", "disk_write_kbps")))
    # GPU processes Glances did not list (the join caveat of the live view)
    for pid, gpu in gpu_by_pid.items():
        if pid in chosen:
            continue
        ppid, create_time = _proc_parent_and_start(pid)
        rows.append(
            sparse(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "create_time": create_time,
                    "name": gpu["name"] or "unknown",
                    "gpu_mem_mib": round(gpu["mem"], 1),
                    "gpu_util_percent": round(gpu["util"], 1) if gpu["util"] else None,
                    "gpus": sorted(gpu["gpus"]),
                }
            )
        )
    rows.sort(key=lambda r: ("cpu_percent" not in r, -r.get("cpu_percent", 0.0)))
    return rows


def _run_pidstat(duration: int, timeout: int) -> subprocess.CompletedProcess[str]:
    """Run pidstat synchronously (called from thread pool)."""
    return subprocess.run(
        ["pidstat", "-d", str(duration), "1"],
        capture_output=True,
        text=True,
        errors="replace",  # process names/paths are bytes, not necessarily UTF-8
        timeout=timeout,
        env={**os.environ, "LC_ALL": "C"},  # stable Average: label and decimal points
    )


def _parse_pidstat(stdout: str) -> str:
    """pidstat -d output as the JSON body served: processes with I/O, named from
    /proc (sync, called from thread pool)."""
    # Parse pidstat output
    # Format: Average:  UID  PID  kB_rd/s  kB_wr/s  kB_ccwr/s  iodelay  Command
    # Fields:    [0]    [1]  [2]    [3]      [4]       [5]       [6]      [7]
    processes: dict[int, dict[str, Any]] = {}

    for line in stdout.strip().split("\n"):
        line: str = line.strip()
        if not line:
            continue

        # Look for "Average:" section (most accurate values)
        if not line.startswith("Average:"):
            continue

        # Skip the column header line
        if "PID" in line and "kB_rd/s" in line:
            continue

        fields: list[str] = line.split()
        if len(fields) < 8:
            continue

        try:
            # Average: UID PID kB_rd/s kB_wr/s kB_ccwr/s iodelay Command
            pid: int = int(fields[2])
            read_kbps: float = float(fields[3])
            write_kbps: float = float(fields[4])

            # Only include processes with actual I/O
            if read_kbps > 0 or write_kbps > 0:
                command: str = fields[7] if len(fields) > 7 else "unknown"
                info: dict[str, str] = get_sanitized_process_info(pid, command, "")
                processes[pid] = {
                    "pid": pid,
                    "read_kbps": read_kbps,
                    "write_kbps": write_kbps,
                    "name": info["name"],
                    "path": info["path"],
                }
        except (ValueError, IndexError):
            continue

    return json.dumps(list(processes.values()))


@router.get("/api/disk-processes")
async def disk_processes(duration: int = 1) -> Response:
    """Get per-process disk I/O using pidstat.

    Args:
        duration: Sample duration in seconds (1-10). Default 1s.
    """
    # Non-blocking lock acquisition - return immediately if capture in progress
    if _disk_lock.locked():
        return Response(
            content=json.dumps(
                {"status": "in_progress", "detail": "Capture already running"}
            ),
            media_type="application/json",
        )
    await _disk_lock.acquire()

    e: Exception
    try:
        # Clamp duration to reasonable range
        duration = max(1, min(duration, 10))

        # pidstat -d: disk I/O stats
        # Args: interval (seconds), count (number of samples)
        result: subprocess.CompletedProcess[str] = await asyncio.to_thread(
            _run_pidstat, duration=duration, timeout=duration + 5
        )

        if result.returncode != 0:
            error_msg: str = result.stderr.strip() or f"Exit code {result.returncode}"
            core.logger.warning("pidstat failed: %s", error_msg)
            return Response(
                content=json.dumps({"error": "pidstat failed", "detail": error_msg}),
                media_type="application/json",
            )

        body: str = await asyncio.to_thread(_parse_pidstat, result.stdout)
        return Response(content=body, media_type="application/json")

    except FileNotFoundError:
        core.logger.debug("pidstat not found")
        return Response(
            content=json.dumps(
                {
                    "error": "pidstat not found",
                    "detail": "Install with: apt install sysstat",
                }
            ),
            media_type="application/json",
        )
    except subprocess.TimeoutExpired:
        core.logger.warning("pidstat timed out")
        return Response(
            content=json.dumps(
                {
                    "error": "pidstat timeout",
                    "detail": f"Command took longer than {duration + 5}s",
                }
            ),
            media_type="application/json",
        )
    except Exception as e:
        core.logger.warning("pidstat error: %s", e)
        return Response(
            content=json.dumps(
                {"error": "Disk processes unavailable", "detail": str(e)}
            ),
            media_type="application/json",
        )
    finally:
        _disk_lock.release()


def _run_nethogs(cycles: int, timeout: int) -> subprocess.CompletedProcess[str]:
    """Run nethogs synchronously (called from thread pool)."""
    return subprocess.run(
        ["nethogs", "-t", "-c", str(cycles), "-d", "1"],
        capture_output=True,
        text=True,
        errors="replace",  # process names/paths are bytes, not necessarily UTF-8
        timeout=timeout,
    )


def _parse_nethogs(stdout: str) -> str:
    """nethogs -t output as the JSON body served: processes with traffic, named
    from /proc (sync, called from thread pool)."""
    # Parse nethogs trace mode output
    # Format: <path>/<pid>/<uid>\t<sent_kb/s>\t<recv_kb/s>
    processes: dict[int, dict[str, Any]] = {}

    for line in stdout.strip().split("\n"):
        line: str = line.strip()
        if not line or line.startswith("Refreshing"):
            continue

        # nethogs -t is tab-separated: program path, sent, received. Splitting
        # on any whitespace would break a program path containing a space.
        fields: list[str] = [f.strip() for f in line.split("\t")]
        if len(fields) < 3:
            continue

        try:
            recv_kbps: float = float(fields[-1])
            sent_kbps: float = float(fields[-2])
            proc_info: str = fields[0]  # e.g., "/usr/bin/firefox/12345/1000"

            # Extract PID from proc_info (format: path/pid/uid)
            parts: list[str] = proc_info.rsplit("/", 2)
            if len(parts) >= 3:
                pid: int = int(parts[-2])
                # The path is the fallback when the process exits before
                # /proc is read. nethogs -l (and some older builds) print the
                # whole command line here, whose arguments may hold secrets:
                # keep only the text before the first whitespace.
                exe_path: str = (parts[0].split() or [""])[0]
                program: str = exe_path.rsplit("/", 1)[-1]
            else:
                continue

            # Aggregate (nethogs outputs multiple lines per process across cycles)
            if pid in processes:
                processes[pid]["sent_kbps"] = max(
                    processes[pid]["sent_kbps"], sent_kbps
                )
                processes[pid]["recv_kbps"] = max(
                    processes[pid]["recv_kbps"], recv_kbps
                )
            else:
                # Get sanitized process info from /proc
                info: dict[str, str] = get_sanitized_process_info(
                    pid, program, exe_path
                )
                processes[pid] = {
                    "pid": pid,
                    "name": info["name"],
                    "path": info["path"],
                    "sent_kbps": sent_kbps,
                    "recv_kbps": recv_kbps,
                }
        except (ValueError, IndexError):
            continue

    return json.dumps(
        [p for p in processes.values() if p["sent_kbps"] > 0 or p["recv_kbps"] > 0]
    )


@router.get("/api/network-processes")
async def network_processes(duration: int = 3) -> Response:
    """Get per-process network bandwidth using nethogs."""
    # Non-blocking lock acquisition - return immediately if capture in progress
    if _nethogs_lock.locked():
        return Response(
            content=json.dumps(
                {"status": "in_progress", "detail": "Capture already running"}
            ),
            media_type="application/json",
        )
    await _nethogs_lock.acquire()

    e: Exception
    try:
        # nethogs requires CAP_NET_ADMIN or root
        # -t: trace mode (stdout instead of ncurses)
        # -c N: run N cycles then exit
        # -d 1: 1 second delay between refreshes
        cycles: int = max(1, min(duration, 60))
        timeout: int = int(cycles * 1.5) + 5
        result: subprocess.CompletedProcess[str] = await asyncio.to_thread(
            _run_nethogs, cycles=cycles, timeout=timeout
        )

        if result.returncode != 0:
            error_msg: str = result.stderr.strip() or f"Exit code {result.returncode}"
            # Log full error to server console
            core.logger.warning("nethogs failed: %s", error_msg)
            if (
                "permission" in error_msg.lower()
                or "operation not permitted" in error_msg.lower()
                or "capabilities" in error_msg.lower()
            ):
                return Response(
                    content=json.dumps(
                        {
                            "error": "nethogs requires capabilities",
                            "detail": "Run ./install.sh --grant-capabilities (README: Process permissions)",
                        }
                    ),
                    media_type="application/json",
                )
            return Response(
                content=json.dumps({"error": "nethogs failed", "detail": error_msg}),
                media_type="application/json",
            )

        body: str = await asyncio.to_thread(_parse_nethogs, result.stdout)
        return Response(content=body, media_type="application/json")

    except FileNotFoundError:
        core.logger.debug("nethogs not found")
        return Response(
            content=json.dumps(
                {
                    "error": "nethogs not found",
                    "detail": "Install with: apt install nethogs",
                }
            ),
            media_type="application/json",
        )
    except subprocess.TimeoutExpired:
        core.logger.warning("nethogs timed out")
        return Response(
            content=json.dumps(
                {
                    "error": "nethogs timeout",
                    "detail": f"Command took longer than {timeout}s",
                }
            ),
            media_type="application/json",
        )
    except Exception as e:
        core.logger.warning("nethogs error: %s", e)
        return Response(
            content=json.dumps(
                {"error": "Network processes unavailable", "detail": str(e)}
            ),
            media_type="application/json",
        )
    finally:
        _nethogs_lock.release()


def _sanitized_processlist(processes: list[dict[str, Any]]) -> str:
    """Glances' process list as the JSON body served: display_name/display_path
    from /proc, and no cmdline (sync, called from thread pool)."""
    proc: dict[str, Any]
    for proc in processes:
        pid: Any = proc.get("pid")
        if pid:
            name: str = proc.get("name", "unknown")
            info: dict[str, str] = get_sanitized_process_info(pid, name)
            proc["display_name"] = info["name"]
            proc["display_path"] = info["path"]
        # Remove cmdline to prevent leaking sensitive data
        proc.pop("cmdline", None)
    return json.dumps(processes)


@router.get("/api/processlist")
async def processlist() -> Response:
    """Get process list from Glances with sanitized display info."""
    glances_url: str = core.state.glances_url
    client: httpx.AsyncClient
    async with core._glances_client() as client:
        error: httpx.RequestError
        try:
            resp: httpx.Response = await client.get(
                f"{glances_url}/api/4/processlist", timeout=10.0
            )
            if resp.status_code != 200:
                return Response(content=resp.content, status_code=resp.status_code)

            # One /proc read per process, and a large body: off the event loop.
            body: str = await asyncio.to_thread(
                lambda: _sanitized_processlist(resp.json())
            )
            return Response(content=body, media_type="application/json")
        except httpx.RequestError as error:
            core.logger.error("Glances API unavailable: %s", error)
            return Response(
                content=json.dumps(
                    {"error": "Glances API unavailable", "detail": str(error)}
                ),
                status_code=502,
                media_type="application/json",
            )
