"""What stands in front of the gateway's routes: the edge secret and the body cap.

Plain ASGI, and no import of the game. A request is refused here before
FastAPI reads or parses a byte of it: the routes that take a pydantic body
(`/v0/episodes`, `/v0/step`, `/v0/register`) otherwise read and parse the
whole body before a handler looks at a token.

- **The edge secret.** A gateway behind a proxy (`spire-bench/PROTOCOL.md`,
  "A gateway on the open internet") answers only a request that carries the
  config's `edge_secret` in `x-spire-bench-edge`, which the proxy adds. A
  request that reaches the gateway any other way gets a 403 and nothing else.
- **The body cap.** No route needs more than a fraction of `MAX_BODY_BYTES`:
  a full `step` batch is under 100 KB, an entry at most 256 KiB.
- **The mark.** Every reply carries `x-spire-bench`, so the proxy can tell
  the gateway's reply from an error page of something between them.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
App = Callable[[MutableMapping[str, Any], Receive, Send], Awaitable[None]]

#: The request header that carries the config's `edge_secret`.
EDGE_HEADER = "x-spire-bench-edge"
#: The reply header every answer of the gateway carries.
MARK_HEADER = "x-spire-bench"
#: The largest request body any route is handed.
MAX_BODY_BYTES = 1 << 20
#: How much of a body over the cap is read and dropped before the 413. An
#: answer sent while the client still writes reaches it as a broken
#: connection, so a body a little over the cap is read to its end; one that
#: goes on past this is cut off.
DRAIN_BYTES = 8 * MAX_BODY_BYTES


class Front:
    """ASGI middleware: the edge secret, then the body cap, then the app."""

    def __init__(
        self,
        app: App,
        edge_secret: str | None = None,
        max_body: int = MAX_BODY_BYTES,
        mark: str = "1",
    ) -> None:
        self.app = app
        self.secret = edge_secret.encode() if edge_secret else None
        self.max_body = max_body
        self.mark = mark.encode()

    async def __call__(self, scope: MutableMapping[str, Any], receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # The API is HTTP only. A websocket has no place here, and would
            # otherwise pass the checks below.
            await send({"type": "websocket.close", "code": 1008})
            return

        async def marked(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [*message.get("headers", []), (MARK_HEADER.encode(), self.mark)]
                message = {**message, "headers": headers}
            await send(message)

        headers = {name.lower(): value for name, value in scope.get("headers", [])}
        if self.secret is not None:
            # Constant time, and before anything else: a caller without the
            # secret learns nothing about the routes behind it.
            if not hmac.compare_digest(headers.get(EDGE_HEADER.encode(), b""), self.secret):
                await _refuse(marked, 403, "forbidden")
                return

        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                await _refuse(marked, 400, "Content-Length is not a number")
                return
            if length > self.max_body + DRAIN_BYTES:
                await _refuse(marked, 413, f"at most {self.max_body} bytes")
                return

        body = bytearray()
        dropped = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":  # the client went away
                return
            chunk = message.get("body", b"")
            if dropped or len(body) + len(chunk) > self.max_body:
                dropped += len(body) + len(chunk)
                body.clear()
                if dropped > self.max_body + DRAIN_BYTES:
                    break
            else:
                body += chunk
            if not message.get("more_body"):
                break
        if dropped:
            await _refuse(marked, 413, f"at most {self.max_body} bytes")
            return

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, replay, marked)


async def _refuse(send: Send, status: int, detail: str) -> None:
    """The reply FastAPI gives for an HTTPException: `{"detail": ...}`."""
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
