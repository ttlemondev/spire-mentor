"""A gateway's check of itself, from where it will serve::

    python -m spire_bench.selfcheck --config bench.json

``scripts/bench-serve-sandboxed.sh CONFIG SOCKET_DIR --check`` runs it inside
the sandbox, so it finds what the sandbox lacks (a runtime file, the game's
text, the host) before an agent does.

It loads the config as the gateway would (a season's commitment and engine
are checked), then serves a copy of it on a Unix socket in a temp folder,
with a key, a token, an edge secret and a state folder of its own: nothing is
written where the season's episodes lie, and no real token or key is used.
Against that it checks that

- a request without the edge secret, or with a wrong one, gets a 403;
- a reply carries the gateway's mark (``x-spire-bench``);
- a body over the cap gets a 413;
- a path with a slash too many gets a 404 and no redirect;
- a random bot plays an episode's first decisions on a real host.

Exit status 0 when every check passed. POSIX only (the socket).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import http.client
import random
import secrets
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from spire_bench.client import BenchError, SpireBench, VecEnv, random_action
from spire_bench.front import EDGE_HEADER, MARK_HEADER, MAX_BODY_BYTES
from spire_bench.gateway import Config, create_app


@contextlib.contextmanager
def served(config: Config, sock: str, start_timeout: float = 120.0) -> Iterator[None]:
    """The gateway of ``config`` on the Unix socket ``sock``, in a thread."""
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(create_app(config), uds=sock, log_level="warning", ws="none")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + start_timeout
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("the gateway did not start")
        time.sleep(0.05)
    try:
        yield
    finally:
        server.should_exit = True
        thread.join(60)


def _raw(
    sock: str, method: str, path: str, headers: dict[str, str], body: bytes | None = None
) -> tuple[int, dict[str, str]]:
    """One request on a fresh connection: the status and the reply's headers."""
    conn = http.client.HTTPConnection("gateway", timeout=60)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(60)
    s.connect(sock)
    conn.sock = s
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()


def run(
    config: Config,
    decisions: int = 30,
    character: str = "Ironclad",
    seed: int = 0,
    out: list[str] | None = None,
) -> bool:
    """Run every check against a private copy of ``config``. True when all passed.

    ``out`` collects one line per check (the command prints them).
    """
    lines = out if out is not None else []
    ok = True

    def check(passed: bool, what: str) -> None:
        nonlocal ok
        ok = ok and passed
        lines.append(f"{'ok  ' if passed else 'FAIL'}  {what}")

    token, edge = secrets.token_hex(16), secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix="bench-selfcheck-") as tmp:
        Path(tmp).chmod(0o700)
        sock = str(Path(tmp) / "gateway.sock")
        private = dataclasses.replace(
            config,
            season_key=secrets.token_bytes(32),
            agents={token: "selfcheck"},
            state_dir=Path(tmp) / "state",
            season_id=None,
            season_episodes=None,
            episode_nos={},
            shard=0,
            shards=1,
            registration=False,
            private=False,
            read_token=None,
            max_running_per_agent=None,
            max_workers=1,
            edge_secret=edge,
        )
        with served(private, sock):
            good = {EDGE_HEADER: edge}

            status, _ = _raw(sock, "GET", "/v0/info", {})
            check(status == 403, f"a request without the edge secret is refused ({status})")
            status, _ = _raw(sock, "GET", "/v0/info", {EDGE_HEADER: "0" * len(edge)})
            check(status == 403, f"a request with a wrong edge secret is refused ({status})")
            status, headers = _raw(sock, "GET", "/v0/info", good)
            check(
                status == 200 and MARK_HEADER in headers,
                f"/v0/info answers with the gateway's mark ({status})",
            )
            status, _ = _raw(
                sock,
                "POST",
                "/v0/step",
                {**good, "Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                b" " * (MAX_BODY_BYTES + 1),
            )
            check(status == 413, f"a body over {MAX_BODY_BYTES} bytes is refused ({status})")
            status, headers = _raw(sock, "GET", "/v0/info/", good)
            check(
                status == 404 and "location" not in headers,
                f"a path with a slash too many is not redirected ({status})",
            )

            bench = SpireBench("http://gateway", token, headers=good, unix_socket=sock)
            rnd = random.Random(seed)
            played = 0
            try:
                env = VecEnv(bench, character, 0, 1)
                obs = env.reset()
                while played < decisions and not env.all_done():
                    obs = env.step([random_action(o, rnd) if o else None for o in obs])
                    played += 1
                state = env.states[0]
                check(
                    played > 0 and "error" not in state,
                    f"a random bot played {played} decisions as {character} "
                    f"on a real host (status: {state.get('status')})",
                )
            except (BenchError, OSError, http.client.HTTPException) as e:
                check(False, f"a random bot could not play ({played} decisions): {e}")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="Check a Spire Bench gateway where it will serve.")
    ap.add_argument("--config", required=True)
    ap.add_argument("--decisions", type=int, default=30, help="how many decisions the bot plays")
    ap.add_argument("--character", default="Ironclad")
    args = ap.parse_args()
    lines: list[str] = []
    try:
        ok = run(Config.load(args.config), args.decisions, args.character, out=lines)
    finally:
        for line in lines:
            print(f"selfcheck: {line}")
    print("selfcheck: passed" if ok else "selfcheck: FAILED", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
