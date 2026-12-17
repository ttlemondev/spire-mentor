"""A work queue of claim files, for runners that fan a fixed list of jobs
over worker processes (``record_corpus.py``, ``search_agent.py --procs``).

Each job has a key (a seed, an episode index). A worker takes the next job
by creating ``<claims>/<key>`` with ``O_CREAT | O_EXCL``: the file system
decides the race, so workers need no coordinator, and a slow job never
holds up the jobs behind it (a static split leaves fast workers idle at the
tail). One launcher owns a queue: a second one's :func:`release` would drop
the first one's live claims.

A worker that dies leaves its claim behind and the job undone. The others
carry on; :func:`unfinished` names the job afterwards, and a launcher that
resumes a stopped run calls :func:`release` first (no worker is running
then, so every claim without a result is stale).
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path


def claim(claims: Path, key: object) -> bool:
    """Take job ``key``; False when another worker has it."""
    try:
        fd = os.open(claims / str(key), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f"{socket.gethostname()} {os.getpid()}\n")
    return True


def jobs(
    claims: Path,
    keys: Iterable[object],
    done: Callable[[object], bool],
    stop: Callable[[], bool] | None = None,
) -> Iterator[object]:
    """The jobs this worker claims, in order, skipping finished ones.

    ``stop`` is asked before each claim: a worker told to stop finishes the
    job it holds and takes no other (a launcher scaling down retires it).
    """
    claims.mkdir(parents=True, exist_ok=True)
    for key in keys:
        if stop is not None and stop():
            return
        if not done(key) and claim(claims, key):
            yield key


def release(claims: Path, done: Callable[[str], bool]) -> int:
    """Drop the claims of unfinished jobs (call only while no worker runs)."""
    n = 0
    if claims.is_dir():
        for p in claims.iterdir():
            if not done(p.name):
                p.unlink()
                n += 1
    return n


def unfinished(claims: Path, done: Callable[[str], bool]) -> list[str]:
    """Claimed jobs without a result: their worker died."""
    if not claims.is_dir():
        return []
    return sorted(p.name for p in claims.iterdir() if not done(p.name))


def default_workers() -> int:
    """Three workers per two CPUs the process may use.

    A worker is a Python process and a host that take turns, so one worker
    per CPU leaves cores idle while each waits on the other. On the 32-thread
    dev box (Regent A10 Instinct) 40 and 48 workers recorded 5% and 8% more
    than 32; the bench agents gained the same way.
    """
    try:
        cpus = len(os.sched_getaffinity(0))
    except AttributeError:
        cpus = os.cpu_count() or 1
    return max(1, cpus * 3 // 2)


def spawn_one(
    k: int, argv: Callable[[int], list[str]], log_dir: Path, nice: int = 0
) -> subprocess.Popen[bytes]:
    """Start worker ``k``, ``python <argv(k)>``, logging to ``log_dir``."""
    log_dir.mkdir(parents=True, exist_ok=True)
    prefix = ["nice", "-n", str(nice)] if nice and sys.platform != "win32" else []
    with open(log_dir / f"worker{k}.log", "a", encoding="utf-8") as log:
        return subprocess.Popen(
            [*prefix, sys.executable, *argv(k)], stdout=log, stderr=subprocess.STDOUT
        )


def spawn(
    n: int, argv: Callable[[int], list[str]], log_dir: Path, nice: int = 0
) -> list[subprocess.Popen[bytes]]:
    """Start ``n`` workers, each ``python <argv(k)>``, logging to ``log_dir``."""
    return [spawn_one(k, argv, log_dir, nice) for k in range(n)]


def available_memory() -> int | None:
    """Bytes the kernel can hand out without swapping (Linux), or None."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return None
