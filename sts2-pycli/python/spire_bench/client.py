"""The Spire Bench client SDK. Standard library only, so it can be copied out.

Batched, vector-env style::

    from spire_bench.client import SpireBench, VecEnv, random_action

    bench = SpireBench("http://127.0.0.1:8640", token="...")
    env = VecEnv(bench, character="Ironclad", ascension=10, n=8)
    obs = env.reset()
    while not env.all_done():
        obs = env.step([random_action(o) if o else None for o in obs])

Every observation lists its ``legal_actions``; :func:`random_action` picks one.

Keep :meth:`VecEnv.receipts` when the episodes end: each is the fingerprint the
published transcript of that episode must replay to (``spire_bench.verify``).
"""

from __future__ import annotations

import gzip
import http.client
import json
import random
import socket
import time
import urllib.parse
from typing import Any


class BenchError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class SpireBench:
    """A thin client for the gateway's HTTP API.

    It keeps one connection open (HTTP/1.1 keep-alive): every decision is a
    round trip, and a fresh TCP (and TLS) handshake per request would add one
    or two more to each. One instance is for one thread.

    With ``wait_for_slot`` > 0, a start the gateway refuses for want of a
    free worker (HTTP 429) is retried for up to that many seconds: nothing
    started, so nothing is lost. Many agent processes can then share one
    gateway's slots without counting them. A start whose reply was lost is never resent, because it may
    have started an episode, and an abandoned episode is a loss.

    Two settings are for an operator on the gateway's own machine, not for an
    agent: ``unix_socket`` connects through that socket in place of the
    address in ``base_url`` (a gateway started with ``--uds``), and
    ``headers`` go out with every request (its ``x-spire-bench-edge``).
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 300.0,
        retries: int = 3,
        wait_for_slot: float = 0.0,
        headers: dict[str, str] | None = None,
        unix_socket: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.retries = retries
        self.wait_for_slot = wait_for_slot
        self.headers = dict(headers or {})
        self.unix_socket = unix_socket
        url = urllib.parse.urlsplit(self.base_url)
        self._tls = url.scheme == "https"
        self._netloc = url.netloc
        self._prefix = url.path
        self._conn: http.client.HTTPConnection | None = None
        self._used = 0.0

    def _connection(self) -> http.client.HTTPConnection:
        if self._conn is None:
            cls = http.client.HTTPSConnection if self._tls else http.client.HTTPConnection
            conn = cls(self._netloc, timeout=self.timeout)
            if self.unix_socket is not None:
                # http.client only connects when it has no socket yet.
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(self.timeout)
                sock.connect(self.unix_socket)
                conn.sock = sock
            self._conn = conn
        return self._conn

    def _drop(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    #: Never sent twice: a start may have begun an episode, and a
    #: registration may have registered the agent (a second try would be
    #: refused as taken, and hide that the token went with the lost reply).
    ONCE = ("/v0/episodes", "/v0/register")
    #: Such a request goes out on a fresh connection when the kept one sat
    #: idle this long: a server may have closed it (uvicorn does after 5 s),
    #: and a request that fails that way cannot be resent.
    IDLE_RECONNECT = 2.0

    def _once(self, method: str, path: str, data: bytes | None) -> tuple[int, bytes]:
        if path in self.ONCE and time.monotonic() - self._used > self.IDLE_RECONNECT:
            self._drop()
        headers = {
            **self.headers,
            "Authorization": f"Bearer {self.token}",
            "Accept-Encoding": "gzip",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        conn = self._connection()
        try:
            conn.request(method, self._prefix + path, body=data, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.getheader("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
        except BaseException:
            self._drop()
            raise
        self._used = time.monotonic()
        if resp.will_close:
            self._drop()
        return resp.status, body

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        is_start = path in self.ONCE
        attempt = 0
        slot_deadline = time.monotonic() + self.wait_for_slot
        while True:
            try:
                status, raw = self._once(method, path, data)
            except (OSError, http.client.HTTPException):
                # Resending is safe: a step names the seq it answers, and the
                # gateway returns the same reply for a repeated one. A start
                # is not: it may have begun an episode.
                if attempt >= self.retries or is_start:
                    raise
                time.sleep(1.0 + attempt)
                attempt += 1
                continue
            if status == 429 and is_start and time.monotonic() < slot_deadline:
                time.sleep(1.0 + random.random())
                continue
            if status >= 400:
                raise BenchError(status, raw.decode("utf-8", "replace"))
            return json.loads(raw)

    def info(self) -> dict[str, Any]:
        return self._call("GET", "/v0/info")

    def start(
        self, character: str, ascension: int, count: int = 1, game_mode: str = "standard"
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"character": character, "ascension": ascension, "count": count}
        if game_mode != "standard":
            body["game_mode"] = game_mode
        return self._call("POST", "/v0/episodes", body)["episodes"]

    def step(self, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self._call("POST", "/v0/step", {"actions": actions})["results"]

    def episode(self, episode_id: str) -> dict[str, Any]:
        return self._call("GET", f"/v0/episodes/{episode_id}")

    def scores(self) -> list[dict[str, Any]]:
        return self._call("GET", "/v0/scores")["scores"]

    # ── an author's account (``spire_bench.author`` is the command line) ─────
    def register(self, invite: str, agent_id: str) -> str:
        """Register ``agent_id`` with the operator's invite. The reply's token
        is shown this once: it becomes this client's token and is returned."""
        reply = self._call("POST", "/v0/register", {"invite": invite, "agent_id": agent_id})
        self.token = reply["token"]
        return self.token

    def entry(self) -> dict[str, Any] | None:
        """This agent's entry as the gateway holds it, or None."""
        return self._call("GET", "/v0/entry")["entry"]

    def put_entry(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Replace this agent's profile (name, author, url, kind, about,
        compute); its fidelity cards stay."""
        return self._call("PUT", "/v0/entry", profile)["entry"]

    def put_card(
        self, character: str, ascension: int, card: dict[str, Any], game_mode: str = "standard"
    ) -> dict[str, Any]:
        """Send a fidelity card (``just bench-fidelity-card --json``), in place
        of the one for the same character, ascension and game mode."""
        body = {
            "character": character,
            "ascension": ascension,
            "game_mode": game_mode,
            "card": card,
        }
        return self._call("PUT", "/v0/entry/card", body)["entry"]

    def entries(self) -> dict[str, dict[str, Any]]:
        """Every entry authors sent in, ``{agent id: entry}``."""
        return self._call("GET", "/v0/entries")["agents"]


class VecEnv:
    """``n`` episodes stepped together; one HTTP request per step."""

    def __init__(
        self,
        bench: SpireBench,
        character: str,
        ascension: int,
        n: int,
        game_mode: str = "standard",
    ) -> None:
        self.bench, self.character, self.ascension, self.n = bench, character, ascension, n
        self.game_mode = game_mode
        self.states: list[dict[str, Any]] = []

    def reset(self) -> list[dict[str, Any] | None]:
        self.states = self.bench.start(self.character, self.ascension, self.n, self.game_mode)
        return self.observations()

    def observations(self) -> list[dict[str, Any] | None]:
        """The observation to act on per episode; None once it is over."""
        return [s.get("observation") if s.get("status") == "running" else None for s in self.states]

    def receipts(self) -> dict[str, str]:
        """Episode id -> the last fingerprint the gateway sent for it."""
        return {s["episode_id"]: s["fingerprint"] for s in self.states if "fingerprint" in s}

    def all_done(self) -> bool:
        return all(s.get("status") != "running" for s in self.states)

    def step(self, actions: list[dict[str, Any] | None]) -> list[dict[str, Any] | None]:
        """``actions[i]`` is ``{"action": ..., "args": ...}`` or None to skip."""
        batch, where = [], []
        for i, (state, act) in enumerate(zip(self.states, actions, strict=True)):
            if act is None or state.get("status") != "running":
                continue
            batch.append({"episode_id": state["episode_id"], "seq": state["seq"], **act})
            where.append(i)
        if batch:
            for i, result in zip(where, self.bench.step(batch), strict=True):
                # A refused action keeps the decision; the result says why.
                self.states[i] = {**self.states[i], **result}
        return self.observations()


def random_action(obs: dict[str, Any], rnd: random.Random | None = None) -> dict[str, Any]:
    """A uniformly random legal action. In combat it plays or drinks 90% of the time."""
    rnd = rnd or random
    legal = obs["legal_actions"]
    if obs.get("decision") == "combat_play":
        active = [a for a in legal if a["action"] in ("play_card", "use_potion")]
        if active and rnd.random() < 0.9:
            legal = active
        else:
            legal = [a for a in legal if a["action"] == "end_turn"] or legal
    pick = rnd.choice(legal)
    act: dict[str, Any] = {"action": pick["action"]}
    if "choose" in pick:
        spec = pick["choose"]
        count = rnd.randint(spec["min"], spec["max"])
        act["args"] = {"indices": ",".join(str(i) for i in rnd.sample(spec["from"], count))}
    elif "args" in pick:
        act["args"] = pick["args"]
    return act


def main() -> int:
    """A random bot: plays ``--episodes`` episodes and prints the outcomes."""
    import argparse

    ap = argparse.ArgumentParser(description="Spire Bench random bot.")
    ap.add_argument("--url", default="http://127.0.0.1:8640")
    ap.add_argument("--token", required=True)
    ap.add_argument("--character", default="Ironclad")
    ap.add_argument("--ascension", type=int, default=0)
    ap.add_argument("--game-mode", default="standard", help="standard or dread (A10 only)")
    ap.add_argument("--episodes", type=int, default=4)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    rnd = random.Random(args.seed)
    env = VecEnv(
        SpireBench(args.url, args.token),
        args.character,
        args.ascension,
        args.episodes,
        args.game_mode,
    )
    obs = env.reset()
    while not env.all_done():
        obs = env.step([random_action(o, rnd) if o else None for o in obs])
    for s in env.states:
        print(json.dumps({"episode_id": s["episode_id"], **s.get("outcome", {})}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
