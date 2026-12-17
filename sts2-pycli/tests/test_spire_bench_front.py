"""The gateway's front (`spire_bench.front`): the edge secret and the body cap.

Without the game: the middleware is plain ASGI and is driven here as a server
would drive it. The gateway behind it, on a socket, is
`test_the_self_check_passes_on_a_real_host`.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from spire_bench.front import DRAIN_BYTES, EDGE_HEADER, MARK_HEADER, Front

PYCLI = Path(__file__).resolve().parent.parent


def call(
    front: Front,
    chunks: list[bytes] | None = None,
    headers: dict[str, str] | None = None,
    method: str = "POST",
) -> tuple[int, dict[str, str], Any]:
    """One request through ``front``: the status, the reply headers, the JSON body."""
    scope = {
        "type": "http",
        "method": method,
        "path": "/v0/step",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    queue = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks or [b""]) - 1}
        for i, c in enumerate(chunks or [b""])
    ]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(0)  # a server hands over the loop here
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        sent.append(message)

    asyncio.run(front(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return (
        start["status"],
        {k.decode(): v.decode() for k, v in start["headers"]},
        json.loads(body),
    )


class Echo:
    """An app that reads the whole body and answers its length."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.calls += 1
        size = 0
        while True:
            message = await receive()
            size += len(message.get("body", b""))
            if not message.get("more_body"):
                break
        body = json.dumps({"bytes": size}).encode()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})


def test_a_request_without_the_edge_secret_never_reaches_the_app():
    app = Echo()
    front = Front(app, edge_secret="s3cret")
    for headers in ({}, {EDGE_HEADER: "wrong!"}, {EDGE_HEADER: ""}, {EDGE_HEADER: "s3cret "}):
        status, reply, body = call(front, [b"{}"], headers)
        assert (status, body) == (403, {"detail": "forbidden"})
        assert MARK_HEADER in reply  # the proxy passes the refusal on as the gateway's
    assert app.calls == 0
    status, _, body = call(front, [b"{}"], {EDGE_HEADER: "s3cret"})
    assert (status, body, app.calls) == (200, {"bytes": 2}, 1)


def test_a_websocket_is_closed_and_the_app_start_up_passes_through():
    app = Echo()
    front = Front(app, edge_secret="s3cret")
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        await asyncio.sleep(0)
        return {"type": "websocket.connect"}

    async def send(message: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        sent.append(message)

    asyncio.run(front({"type": "websocket", "headers": []}, receive, send))
    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert app.calls == 0

    seen: list[str] = []

    async def lifespan_app(scope: Any, receive: Any, send: Any) -> None:
        await asyncio.sleep(0)
        seen.append(scope["type"])

    asyncio.run(Front(lifespan_app, edge_secret="s3cret")({"type": "lifespan"}, receive, send))
    assert seen == ["lifespan"]


def test_a_gateway_without_an_edge_secret_answers_everyone_and_marks_the_reply():
    status, reply, body = call(Front(Echo(), mark="0.3"), [b"abc"])
    assert (status, body) == (200, {"bytes": 3})
    assert reply[MARK_HEADER] == "0.3"


def test_a_body_at_the_cap_passes_and_one_byte_more_is_refused_unread_by_the_app():
    app = Echo()
    front = Front(app, max_body=1000)
    # In pieces, as a client that declares no length sends it.
    assert call(front, [b"x" * 400, b"x" * 400, b"x" * 200])[::2] == (200, {"bytes": 1000})
    status, _, body = call(front, [b"x" * 400, b"x" * 400, b"x" * 201])
    assert (status, body) == (413, {"detail": "at most 1000 bytes"})
    assert app.calls == 1


def test_a_declared_length_far_over_the_cap_is_refused_before_a_byte_is_read():
    app = Echo()
    front = Front(app, max_body=1000)
    status, _, _ = call(front, [b"never read"], {"Content-Length": str(1001 + DRAIN_BYTES)})
    assert (status, app.calls) == (413, 0)
    assert call(front, [b""], {"Content-Length": "many"})[0] == 400


def test_a_body_that_never_ends_is_cut_off():
    app = Echo()
    front = Front(app, max_body=1000)
    chunk = b"x" * (1 << 20)
    # More chunks than the front will read: it must answer before the last.
    status, _, _ = call(front, [chunk] * (DRAIN_BYTES // len(chunk) + 8))
    assert (status, app.calls) == (413, 0)


# ── on a real host ──────────────────────────────────────────────────────────


@pytest.mark.oracle
@pytest.mark.skipif(sys.platform == "win32", reason="a Unix socket")
def test_the_self_check_passes_on_a_real_host(tmp_path: Path):
    """The gateway on a socket: refuses without the secret, caps the body,
    does not redirect, and a bot plays on it."""
    from spire_bench import selfcheck
    from spire_bench.gateway import Config

    lines: list[str] = []
    config = Config(season_key=bytes(32), agents={}, state_dir=tmp_path / "state")
    assert selfcheck.run(config, decisions=6, out=lines), "\n".join(lines)
    assert len(lines) == 6 and all(line.startswith("ok") for line in lines), lines
    assert not (tmp_path / "state").exists()  # the check keeps its own state


def _bwrap_works() -> bool:
    if sys.platform != "linux" or shutil.which("bwrap") is None:
        return False
    probe = ["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"]
    return subprocess.run(probe, capture_output=True, check=False).returncode == 0


@pytest.mark.oracle
@pytest.mark.slow
@pytest.mark.skipif(not _bwrap_works(), reason="bubblewrap cannot make a sandbox here")
def test_the_sandbox_reaches_nothing_and_the_gateway_plays_inside_it(tmp_path: Path):
    """`bench-serve-sandboxed.sh --check`: no network, no home folder, a
    read-only checkout, and the self-check passes inside."""
    config = tmp_path / "bench.json"
    config.write_text(
        json.dumps(
            {
                "season_key": "00" * 32,
                "agents": {},
                "state_dir": "state",
                "max_workers": 1,
                "edge_secret": "only-for-this-test",
            }
        ),
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            str(PYCLI / "scripts" / "bench-serve-sandboxed.sh"),
            str(config),
            str(tmp_path / "sock"),
            "--check",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=540,
        env={**os.environ, "BENCH_CHECK_DECISIONS": "6"},
    )
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "no network, no home folder, the checkout is read-only" in out
    assert "selfcheck: passed" in out
