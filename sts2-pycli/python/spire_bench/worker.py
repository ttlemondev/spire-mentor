"""One referee worker: a headless host process in referee mode.

One process plays one episode (the game keeps run state in singletons). The
host speaks newline-delimited JSON on stdin and stdout
(``spire-bench/PROTOCOL.md``, "Worker lifecycle").
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from typing import Any

import sts2_client

from spire_bench.protocol import VIEW_VERSION

# The host refuses every other command in referee mode; the gateway only ever
# sends these.
_ALLOWED = {"start_run", "action", "quit"}


def engine_hash(version: str | None = None) -> str:
    """sha256 over the game DLL and the host assembly that run the episodes."""
    ver = version or sts2_client.GAME_VERSION
    h = hashlib.sha256()
    host_dir = os.path.dirname(sts2_client.headless_bin(ver))
    for path in (
        os.path.join(sts2_client.lib_dir(ver), "sts2.dll"),
        os.path.join(host_dir, "Sts2Headless.dll"),
    ):
        with open(path, "rb") as fh:
            h.update(hashlib.sha256(fh.read()).digest())
    return h.hexdigest()


class WorkerError(RuntimeError):
    """The host died, stopped answering, or did not start.

    ``kind`` is ``"exited"`` (the process ended or its pipe closed),
    ``"timeout"`` (no reply in time) or ``"start"`` (it did not come up in
    referee mode). ``spire_bench.verify`` replays a failure only of the same
    kind.
    """

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


class RefereeWorker:
    """An async handle on one referee host process."""

    #: Seconds ``close`` waits for the host to exit after ``quit``, for it to
    #: be reaped after a kill, and for the stderr drain to finish. Every wait
    #: in ``close`` is bounded: it runs in ``finally`` blocks, where a hang
    #: would hide the error that got there (GH #1973).
    QUIT_WAIT = 10.0
    KILL_WAIT = 10.0
    STDERR_WAIT = 5.0

    def __init__(self, proc: asyncio.subprocess.Process, reply_timeout: float) -> None:
        self._proc = proc
        self._timeout = reply_timeout
        self.world_errors = 0
        #: The host's .NET runtime version (its ready line), or None.
        self.runtime: str | None = None
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    @classmethod
    async def spawn(cls, reply_timeout: float | None = None) -> RefereeWorker:
        env = os.environ.copy()
        env["STS2_REFEREE"] = "1"
        # Operator diagnostics stay off on a scoring worker.
        env.pop("STS2_REFEREE_DIAG", None)
        proc = await asyncio.create_subprocess_exec(
            *sts2_client.headless_cmd(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=sts2_client.REPO_ROOT,
            limit=64 * 1024 * 1024,
        )
        worker = cls(proc, reply_timeout or sts2_client.reply_timeout())
        try:
            ready = await worker._read()
        except WorkerError:
            # A host that never said ready is still running: stop it.
            await worker.close()
            raise
        if ready.get("type") != "ready" or ready.get("referee") is not True:
            await worker.close()
            raise WorkerError(f"host did not start in referee mode: {ready}", "start")
        if ready.get("view_version") != VIEW_VERSION:
            await worker.close()
            raise WorkerError(
                f"host speaks view {ready.get('view_version')}, this code {VIEW_VERSION}", "start"
            )
        worker.runtime = ready.get("runtime")
        return worker

    async def _drain_stderr(self) -> None:
        stream = self._proc.stderr
        assert stream is not None
        while line := await stream.readline():
            if sts2_client.is_world_error_line(line.decode("utf-8", "replace")):
                self.world_errors += 1

    async def _read(self) -> dict[str, Any]:
        return (await self._read_raw())[0]

    async def _read_raw(self) -> tuple[dict[str, Any], bytes]:
        """The host's next reply, parsed, and the line it came in (stripped).

        The line is what protocol 0.3 hashes into the receipt and what the
        gateway forwards to the agent, so it is never re-encoded.
        """
        stream = self._proc.stdout
        assert stream is not None
        while True:
            try:
                line = await asyncio.wait_for(stream.readline(), self._timeout)
            except TimeoutError as exc:
                raise WorkerError("host did not answer in time", "timeout") from exc
            if not line:
                raise WorkerError("host exited", "exited")
            raw = line.strip()
            if raw.startswith(b"{"):
                return json.loads(raw), raw

    async def send(self, cmd: dict[str, Any]) -> dict[str, Any]:
        return (await self.send_raw(cmd))[0]

    async def send_raw(self, cmd: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
        """Send ``cmd``; the reply, parsed, and its raw line."""
        if cmd.get("cmd") not in _ALLOWED:
            raise ValueError(f"command not allowed on a referee worker: {cmd.get('cmd')}")
        stdin = self._proc.stdin
        assert stdin is not None
        try:
            stdin.write((json.dumps(cmd) + "\n").encode())
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise WorkerError("host pipe closed", "exited") from exc
        return await self._read_raw()

    async def close(self) -> None:
        if self._proc.returncode is None:
            try:
                assert self._proc.stdin is not None
                self._proc.stdin.write(b'{"cmd":"quit"}\n')
                await self._proc.stdin.drain()
                await asyncio.wait_for(self._proc.wait(), self.QUIT_WAIT)
            except (OSError, TimeoutError, AssertionError):
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass
                # ``Process.wait`` also waits for the pipes to close (Python
                # 3.12+), so a process that handed them to a child of its own
                # (``dotnet run``) is never "done" after the kill: close our
                # ends instead of waiting on the child.
                try:
                    await asyncio.wait_for(self._proc.wait(), self.KILL_WAIT)
                except TimeoutError:
                    transport = getattr(self._proc, "_transport", None)
                    if transport is not None:
                        transport.close()
        try:
            await asyncio.wait_for(self._stderr_task, self.STDERR_WAIT)
        except TimeoutError:
            self._stderr_task.cancel()
