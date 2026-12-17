"""The Spire Bench gateway: HTTP in front of a pool of referee workers.

Run it::

    just bench-serve bench.json 8640   # from sts2-pycli/

``bench.json`` (a season server; a dev server gives ``"season_key": "<hex>"``
instead of ``season``, and its limits in the file)::

    {
      "season": {"dir": "season/", "drand_randomness": "<hex>"},
      "agents": {"<bearer token>": "<agent id>"},
      "state_dir": "bench-state",
      "max_workers": 8,           (or "auto": as many hosts as free memory holds)
      "registration": true,       (authors register with an invite; off unless set)
      "max_running_per_agent": 4, (one agent's running episodes; no cap unless set)
      "private": true,            (the open endpoints need a token too)
      "read_token": "<secret>",   (private: a token that reads and plays nothing)
      "edge_secret": "<secret>"   (behind a proxy: every request must carry it)
    }

A season server takes its limits from the commitment and refuses to start
when ``K`` does not match it, or when its engine is not the committed one.

Endpoints (``spire-bench/PROTOCOL.md``, "Gateway"): ``GET /v0/info``,
``POST /v0/episodes``, ``POST /v0/step``, ``GET /v0/episodes/{id}``,
``GET /v0/scores``, and for an author ``POST /v0/register``, ``GET`` and
``PUT /v0/entry``, ``PUT /v0/entry/card``, ``GET /v0/entries``. Every request
but ``/v0/info``, ``/v0/scores``, ``/v0/entries`` and ``/v0/register`` carries
``Authorization: Bearer <token>``; on a private server the first three do too.

An agent is the operator's (the ``agents`` map) or registered
(``spire_bench.registry``, ``<state_dir>/registry.jsonl``): both play alike.

For agents on other machines the gateway listens on a Unix socket (``--uds``)
inside a sandbox (``scripts/bench-serve-sandboxed.sh``), and a proxy in front
adds the config's ``edge_secret`` to each request (``spire_bench.front``;
``spire-bench/PROTOCOL.md``, "A gateway on the open internet").
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import gzip
import hmac
import json
import multiprocessing
import signal
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sts2_client
from fastapi import FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from spire_bench import fidelity, registry
from spire_bench.entries import CHARACTERS, MAX_ASCENSION, EntryError, EntryStore
from spire_bench.episode import RUNNING, VOID, Episode, Limits
from spire_bench.front import Front
from spire_bench.keys import episode_key, episode_label
from spire_bench.protocol import (
    DREAD,
    DREAD_ASCENSION,
    PROTOCOL_VERSION,
    STANDARD,
    VIEW_VERSION,
    modes_for,
)
from spire_bench.scoring import score
from spire_bench.season import SeasonError, open_season
from spire_bench.worker import RefereeWorker, WorkerError, engine_hash

#: The largest body ``PUT /v0/entry`` and ``PUT /v0/entry/card`` take. A card
#: is a few KB.
MAX_ENTRY_BYTES = 256 * 1024


@dataclass
class Config:
    season_key: bytes
    agents: dict[str, str]
    state_dir: Path
    max_workers: int = 8
    max_batch: int = 256
    limits: Limits = field(default_factory=Limits)
    reaper_interval: float = 1.0
    # sha256 of the season's commitment; None for a dev server keyed directly.
    season_id: str | None = None
    # A season's fixed episode count (the commitment's ``episodes``) for each
    # entry: an agent's runs of one character at one ascension and game mode.
    # None when the season fixes none.
    season_episodes: int | None = None
    # Dev servers only: the episode numbers each agent gets, in order, instead
    # of 0, 1, 2, ... (rerunning chosen episodes of an earlier run).
    episode_nos: dict[str, list[int]] = field(default_factory=dict)
    # Dev servers only (``--shards``): this process is shard ``shard`` of
    # ``shards`` and numbers an agent's episodes shard, shard + shards, ...
    shard: int = 0
    shards: int = 1
    # gzip level for responses to agents that accept it; 0 sends them plain
    # (behind a proxy that compresses).
    gzip_level: int = 1
    # Authors register agents with an invite (``spire_bench.registry``).
    registration: bool = False
    # The most episodes one agent has running at a time; None for no cap.
    max_running_per_agent: int | None = None
    # ``/v0/info``, ``/v0/scores`` and ``/v0/entries`` need a token: an
    # agent's, or ``read_token`` (the site builder's, which plays nothing).
    private: bool = False
    read_token: str | None = None
    # What a submitted fidelity card is held to: the season's failure budget.
    failure_budget: float | None = None
    # Behind a proxy: only a request that carries this in ``x-spire-bench-edge``
    # is answered (``spire_bench.front``). None answers every request.
    edge_secret: str | None = None

    @staticmethod
    def _served(raw: dict[str, Any]) -> dict[str, Any]:
        """The settings of the server, not of the season: the same keys in a
        dev server's and a season server's file."""
        cap = raw.get("max_running_per_agent")
        return {
            "registration": bool(raw.get("registration")),
            "max_running_per_agent": None if cap is None else int(cap),
            "private": bool(raw.get("private")),
            "read_token": raw.get("read_token") or None,
            "edge_secret": raw.get("edge_secret") or None,
        }

    @classmethod
    def load(cls, path: str | Path) -> Config:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if "season" in raw:
            return cls._load_season(raw)
        return cls(
            season_key=bytes.fromhex(raw["season_key"]),
            agents=dict(raw["agents"]),
            state_dir=Path(raw.get("state_dir", "bench-state")),
            max_workers=_max_workers(raw.get("max_workers", 8)),
            max_batch=int(raw.get("max_batch", 256)),
            limits=Limits(
                decision_deadline=float(raw.get("decision_deadline", 600)),
                run_deadline=float(raw.get("run_deadline", 6 * 3600)),
                max_invalid=int(raw.get("max_invalid", 20)),
                max_rounds=_max_rounds(raw, 100),
            ),
            episode_nos={a: [int(n) for n in ns] for a, ns in raw.get("episode_nos", {}).items()},
            failure_budget=raw.get("failure_budget"),
            **cls._served(raw),
        )

    @classmethod
    def _load_season(cls, raw: dict[str, Any]) -> Config:
        """A season server: the key comes from the commitment's ``K`` and the
        drand round's randomness, and the limits are the committed ones.

        ``"season": {"dir": "season/", "drand_randomness": "<hex>"}``; the dir
        holds ``commitment.json`` and ``K.secret`` (``spire_bench.season``).
        """
        season = raw["season"]
        d = Path(season["dir"])
        commitment = json.loads((d / "commitment.json").read_text(encoding="utf-8"))
        k = bytes.fromhex((d / "K.secret").read_text(encoding="utf-8").strip())
        key, sid = open_season(commitment, k, bytes.fromhex(season["drand_randomness"]))
        if commitment["game_version"] != sts2_client.GAME_VERSION:
            raise SeasonError(
                f"the season commits to {commitment['game_version']}, "
                f"this server runs {sts2_client.GAME_VERSION}"
            )
        if commitment["engine_hash"] != engine_hash(commitment["game_version"]):
            raise SeasonError("this server's engine is not the committed one")
        # A season committed before the view contract had a version names none.
        if commitment.get("view_version", VIEW_VERSION) != VIEW_VERSION:
            raise SeasonError(
                f"the season commits to view {commitment['view_version']}, "
                f"this server speaks {VIEW_VERSION}"
            )
        lim = commitment["limits"]
        return cls(
            season_key=key,
            agents=dict(raw["agents"]),
            state_dir=Path(raw.get("state_dir", "bench-state")),
            max_workers=_max_workers(raw.get("max_workers", 8)),
            max_batch=int(raw.get("max_batch", 256)),
            limits=Limits(
                decision_deadline=float(lim["decision_deadline"]),
                run_deadline=float(lim["run_deadline"]),
                max_invalid=int(lim["max_invalid"]),
                # A season committed before the cap existed has none.
                max_rounds=_max_rounds(lim, None),
            ),
            season_id=sid,
            season_episodes=commitment.get("episodes"),
            failure_budget=commitment.get("failure_budget", fidelity.DEFAULT_BUDGET),
            **cls._served(raw),
        )


#: A running episode's host: about 170 MB resident (measured, Regent A10).
HOST_BYTES = 200 * 2**20
#: Memory a gateway leaves free for everything else on the machine.
RESERVE_BYTES = 2 * 2**30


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


def _max_workers(v: Any) -> int:
    """``max_workers`` from the config; ``"auto"`` sizes it by free memory.

    A host whose agent is far away mostly waits: it costs memory, not CPU.
    So the slots a server can give remote agents are bounded by memory, and
    the agents (``search_agent.py --procs auto``) find how many pay.
    """
    if v != "auto":
        return int(v)
    mem = available_memory()
    if mem is None:
        return 8
    return max(1, (mem - RESERVE_BYTES) // HOST_BYTES)


def _max_rounds(raw: dict[str, Any], default: int | None) -> int | None:
    v = raw.get("max_rounds", default)
    return None if v is None else int(v)


class StartRequest(BaseModel):
    character: str
    ascension: int = Field(ge=0, le=MAX_ASCENSION)
    count: int = Field(default=1, ge=1, le=256)
    #: ``standard`` or ``dread`` (GH #2153).
    game_mode: str = STANDARD


class Action(BaseModel):
    episode_id: str
    seq: int
    action: str
    args: dict[str, Any] | None = None


class RegisterRequest(BaseModel):
    invite: str = Field(max_length=200)
    agent_id: str = Field(max_length=200)


class StepRequest(BaseModel):
    actions: list[Action]


class Bench:
    """The gateway's state: episodes, the episode index and the worker slots."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.game_version = sts2_client.GAME_VERSION
        self.engine = engine_hash(self.game_version)
        self.episodes: dict[str, Episode] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.next_no: dict[str, int] = {}
        # Episodes started per entry (agent, character, ascension, game mode).
        self.started: dict[tuple[str, str, int, str], int] = {}
        self.transcripts = config.state_dir / "transcripts"
        self.transcripts.mkdir(parents=True, exist_ok=True)
        self.index = config.state_dir / "episodes.jsonl"
        self._registry_fault = ""
        self.registry = registry.Registry(
            config.state_dir / registry.FILE, list(config.agents.values())
        )
        self.entries = EntryStore(config.state_dir / "entries", config.failure_budget)
        self._load_index()
        # An id with episodes is taken, whoever held it: an operator's agent
        # that left the config keeps its rows, and nobody registers into them.
        self.registry.reserved |= {str(r["agent_id"]).lower() for r in self.records.values()}

    # ── the episode index ───────────────────────────────────────────────────
    def _append_index(self, row: dict[str, Any]) -> None:
        with open(self.index, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    def _load_index(self) -> None:
        if self.index.exists():
            with open(self.index, encoding="utf-8") as fh:
                for line in fh:
                    row = json.loads(line)
                    if row["type"] == "start":
                        rec = {
                            k: row[k] for k in ("episode_id", "agent_id", "character", "ascension")
                        }
                        rec["game_mode"] = row.get("game_mode", STANDARD)
                        self.records[row["episode_id"]] = {**rec, "status": RUNNING}
                        entry = (
                            rec["agent_id"],
                            rec["character"],
                            int(rec["ascension"]),
                            rec["game_mode"],
                        )
                        self.started[entry] = self.started.get(entry, 0) + 1
                        no = int(row["episode_no"])
                        self.next_no[row["agent_id"]] = max(
                            self.next_no.get(row["agent_id"], 0), no + self.config.shards
                        )
                    elif row["type"] == "end":
                        self.records[row["episode_id"]]["status"] = row["status"]
        # Episodes a previous server left running died with it: the referee
        # failed, not the agent. One that wrote its transcript's end row before
        # the index caught up keeps that outcome.
        for eid, rec in self.records.items():
            if rec["status"] != RUNNING:
                continue
            path = self.transcripts / f"{eid}.jsonl"
            last: dict[str, Any] = {}
            if path.exists():
                lines = path.read_text(encoding="utf-8").splitlines()
                last = json.loads(lines[-1]) if lines else {}
            if last.get("type") == "end":
                rec["status"] = last["status"]
                reason = last["reason"]
            else:
                rec["status"], reason = VOID, "server_restart"
                with open(path, "a", encoding="utf-8") as fh:
                    end = {"type": "end", "status": VOID, "reason": reason, "t": time.time()}
                    fh.write(json.dumps(end, sort_keys=True) + "\n")
            self._append_index(
                {"type": "end", "episode_id": eid, "status": rec["status"], "reason": reason}
            )

    def agent_for(self, authorization: str | None) -> str:
        token = (authorization or "").removeprefix("Bearer ").strip()
        for known, agent in self.config.agents.items():
            if token and hmac.compare_digest(token.encode(), known.encode()):
                return agent
        registered = self.registry.agent_for(token)
        if registered is not None:
            return registered
        raise HTTPException(401, "unknown token")

    def reader(self, authorization: str | None) -> None:
        """Let a request read what is open on a public server: on a private
        one it needs an agent's token or the read token."""
        if not self.config.private:
            return
        token = (authorization or "").removeprefix("Bearer ").strip()
        known = self.config.read_token
        if token and known and hmac.compare_digest(token.encode(), known.encode()):
            return
        self.agent_for(authorization)

    def running(self) -> int:
        return sum(1 for ep in self.episodes.values() if ep.status == RUNNING)

    async def _end(self, ep: Episode) -> None:
        self.records[ep.episode_id]["status"] = ep.status
        self._append_index(
            {"type": "end", "episode_id": ep.episode_id, "status": ep.status, "reason": ep.reason}
        )
        # Keep finished episodes queryable, but drop the worker handle.
        ep.worker = None

    async def _settle(self, ep: Episode) -> None:
        if ep.status != RUNNING and self.records[ep.episode_id]["status"] == RUNNING:
            await self._end(ep)

    # ── requests ────────────────────────────────────────────────────────────
    async def start(self, agent: str, req: StartRequest) -> list[dict[str, Any]]:
        if req.character not in CHARACTERS:
            raise HTTPException(400, f"character must be one of {', '.join(CHARACTERS)}")
        modes = modes_for(self.game_version)
        if req.game_mode not in modes:
            raise HTTPException(
                400, f"game_mode must be one of {', '.join(modes)} on {self.game_version}"
            )
        if req.game_mode == DREAD and req.ascension != DREAD_ASCENSION:
            # The game's lobby always starts Dread at A10; say so rather than
            # override the request (the host would).
            raise HTTPException(400, f"a dread run is ascension {DREAD_ASCENSION}")
        if self.running() + req.count > self.config.max_workers:
            raise HTTPException(
                429, f"{self.config.max_workers - self.running()} worker slots free"
            )
        cap = self.config.max_running_per_agent
        if cap is not None:
            mine = sum(
                1 for ep in self.episodes.values() if ep.agent_id == agent and ep.status == RUNNING
            )
            if mine + req.count > cap:
                # Nothing started, as with the worker slots: the agent can
                # ask again when one of its episodes has ended.
                raise HTTPException(
                    429, f"an agent runs {cap} episodes at a time; {max(cap - mine, 0)} free"
                )
        mem = available_memory()
        if mem is not None and mem < RESERVE_BYTES // 2 + req.count * HOST_BYTES:
            # Out of memory before out of slots: a host that cannot start
            # would void the episode, so refuse it instead (nothing starts).
            raise HTTPException(429, "not enough free memory for another host")
        entry = (agent, req.character, req.ascension, req.game_mode)
        fixed = self.config.season_episodes
        if fixed is not None:
            left = fixed - self.started.get(entry, 0)
            if req.count > left:
                # The count is the season's, not the agent's: no extra tries.
                raise HTTPException(
                    409,
                    f"the season is {fixed} episodes for a character at an ascension; "
                    f"{max(left, 0)} left for {req.character} A{req.ascension}",
                )
        queue = self.config.episode_nos.get(agent)
        if queue is not None:
            if len(queue) < req.count:
                raise HTTPException(409, f"{len(queue)} listed episodes left")
            if any(episode_label(agent, n) in self.records for n in queue[: req.count]):
                raise HTTPException(409, "a listed episode was already played")
        eps = []
        for _ in range(req.count):
            if queue is not None:
                no = queue.pop(0)
                self.next_no[agent] = max(self.next_no.get(agent, 0), no + 1)
            else:
                no = self.next_no.get(agent, self.config.shard)
                self.next_no[agent] = no + self.config.shards
            self.started[entry] = self.started.get(entry, 0) + 1
            label = episode_label(agent, no)
            ep = Episode(
                episode_id=label,
                agent_id=agent,
                episode_no=no,
                character=req.character,
                ascension=req.ascension,
                label=label,
                limits=self.config.limits,
                transcript_path=self.transcripts / f"{label}.jsonl",
                season_id=self.config.season_id,
                game_mode=req.game_mode,
            )
            self.episodes[label] = ep
            self.records[label] = {
                "episode_id": label,
                "agent_id": agent,
                "character": req.character,
                "ascension": req.ascension,
                "game_mode": req.game_mode,
                "status": RUNNING,
            }
            start_row: dict[str, Any] = {
                "type": "start",
                "episode_id": label,
                "agent_id": agent,
                "episode_no": no,
                "character": req.character,
                "ascension": req.ascension,
                "t": time.time(),
            }
            if req.game_mode != STANDARD:
                start_row["game_mode"] = req.game_mode
            self._append_index(start_row)
            eps.append(ep)

        async def boot(ep: Episode) -> dict[str, Any]:
            ep.open_transcript(self.game_version, self.engine)
            try:
                worker = await RefereeWorker.spawn()
            except WorkerError as exc:
                await ep.finish(VOID, "worker_error", detail=str(exc))
            else:
                key = episode_key(self.config.season_key, agent, ep.episode_no)
                await ep.start(worker, key)
            await self._settle(ep)
            return ep.view()

        return list(await asyncio.gather(*(boot(ep) for ep in eps)))

    def encode(self, agent: str, views: list[dict[str, Any]]) -> bytes:
        """``views`` as a JSON array body, each observation forwarded raw."""
        out = []
        for v in views:
            ep = self.owned(agent, str(v.get("episode_id")))
            out.append(ep.encode(v) if ep is not None else json.dumps(v).encode())
        return b", ".join(out)

    def owned(self, agent: str, episode_id: str) -> Episode | None:
        ep = self.episodes.get(episode_id)
        return ep if ep is not None and ep.agent_id == agent else None

    async def step(self, agent: str, req: StepRequest) -> list[dict[str, Any]]:
        if len(req.actions) > self.config.max_batch:
            raise HTTPException(400, f"at most {self.config.max_batch} actions per batch")
        seen: set[str] = set()

        async def one(a: Action) -> dict[str, Any]:
            if a.episode_id in seen:
                return {"episode_id": a.episode_id, "error": {"code": "duplicate_in_batch"}}
            seen.add(a.episode_id)
            ep = self.owned(agent, a.episode_id)
            if ep is None:
                return {"episode_id": a.episode_id, "error": {"code": "unknown_episode"}}
            out = await ep.step(a.seq, a.action, a.args)
            await self._settle(ep)
            return out

        return list(await asyncio.gather(*(one(a) for a in req.actions)))

    async def reap(self) -> None:
        # An operator's command (a new invite, a new token, a revoked agent)
        # wrote to the registry: one stat a tick. A log that cannot be read
        # must not end this task, which also enforces every deadline: the
        # registry keeps what it read last, and says so once per change.
        try:
            self.registry.refresh()
        except registry.RegistryError as e:
            if str(e) != self._registry_fault:
                print(f"spire-bench: {e}", file=sys.stderr)
            self._registry_fault = str(e)
        else:
            self._registry_fault = ""
        now = time.time()
        for ep in list(self.episodes.values()):
            await ep.check_deadlines(now)
            await self._settle(ep)

    async def close(self) -> None:
        for ep in self.episodes.values():
            if ep.status == RUNNING:
                await ep.finish(VOID, "server_shutdown")
                await self._settle(ep)


#: Responses at least this long go out gzipped to an agent that accepts it.
#: An observation is ~28 KB of JSON and ~5 KB gzipped at level 1 (0.07 ms of
#: CPU): a fifth of the bandwidth. On a kept-alive connection it saves no
#: latency (netem at 90 and 150 ms round trips: same time per decision).
GZIP_MIN = 1024


def _respond(body: bytes, accept_encoding: str | None, level: int = 1) -> Response:
    if level > 0 and len(body) >= GZIP_MIN and "gzip" in (accept_encoding or ""):
        return Response(
            gzip.compress(body, level, mtime=0),
            media_type="application/json",
            headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
        )
    return Response(body, media_type="application/json")


def _json(obj: Any, accept_encoding: str | None = None) -> Response:
    return _respond(json.dumps(obj).encode(), accept_encoding)


def create_app(config: Config) -> FastAPI:
    bench = Bench(config)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async def reaper() -> None:
            while True:
                await asyncio.sleep(config.reaper_interval)
                await bench.reap()

        task = asyncio.create_task(reaper())
        try:
            yield
        finally:
            task.cancel()
            await bench.close()

    app = FastAPI(
        title="Spire Bench gateway",
        version=PROTOCOL_VERSION,
        lifespan=lifespan,
        # A redirect to the path with or without its slash would name the
        # host the request came for: behind a proxy, the address it hides.
        redirect_slashes=False,
    )
    # Before any route reads a body: the edge secret, then the body cap.
    app.add_middleware(Front, edge_secret=config.edge_secret, mark=PROTOCOL_VERSION)
    app.state.bench = bench

    @app.get("/v0/info")
    async def info(authorization: str | None = Header(None)) -> dict[str, Any]:
        bench.reader(authorization)
        return {
            "protocol": PROTOCOL_VERSION,
            "season_id": config.season_id,
            "game_version": bench.game_version,
            "engine_hash": bench.engine,
            "view_version": VIEW_VERSION,
            "characters": list(CHARACTERS),
            "max_ascension": MAX_ASCENSION,
            "game_modes": list(modes_for(bench.game_version)),
            "max_workers": config.max_workers,
            "max_batch": config.max_batch,
            "decision_deadline": config.limits.decision_deadline,
            "run_deadline": config.limits.run_deadline,
            "max_invalid": config.limits.max_invalid,
            "max_rounds": config.limits.max_rounds,
            "max_running_per_agent": config.max_running_per_agent,
            "registration": config.registration,
        }

    # The two hot endpoints encode their reply once with ``json`` and return the
    # bytes: FastAPI would otherwise re-validate and re-serialize every
    # observation through pydantic (a tenth of the gateway's CPU under load).
    @app.post("/v0/episodes")
    async def start(
        req: StartRequest,
        authorization: str | None = Header(None),
        accept_encoding: str | None = Header(None),
    ) -> Response:
        agent = bench.agent_for(authorization)
        views = bench.encode(agent, await bench.start(agent, req))
        return _respond(b'{"episodes": [' + views + b"]}", accept_encoding, config.gzip_level)

    @app.post("/v0/step")
    async def step(
        req: StepRequest,
        authorization: str | None = Header(None),
        accept_encoding: str | None = Header(None),
    ) -> Response:
        agent = bench.agent_for(authorization)
        views = bench.encode(agent, await bench.step(agent, req))
        return _respond(b'{"results": [' + views + b"]}", accept_encoding, config.gzip_level)

    @app.get("/v0/episodes/{episode_id}")
    async def episode(episode_id: str, authorization: str | None = Header(None)) -> dict[str, Any]:
        agent = bench.agent_for(authorization)
        ep = bench.owned(agent, episode_id)
        if ep is None:
            raise HTTPException(404, "unknown episode")
        return ep.view()

    @app.get("/v0/scores")
    async def scores(authorization: str | None = Header(None)) -> dict[str, Any]:
        bench.reader(authorization)
        return {"scores": score(bench.records.values())}

    # ── registration and entries ────────────────────────────────────────────
    async def sent(request: Request) -> Any:
        """The JSON body of an author's request, capped.

        A body over the cap is read to its end and dropped, not kept: an
        answer sent while the client is still writing reaches it as a broken
        connection, not as the 413. Only an agent's token gets this far.
        """
        raw = bytearray()
        over = False
        async for chunk in request.stream():
            over = over or len(raw) + len(chunk) > MAX_ENTRY_BYTES
            if not over:
                raw += chunk
        if over:
            raise HTTPException(413, f"at most {MAX_ENTRY_BYTES} bytes")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError) as e:
            raise HTTPException(400, f"not JSON: {e}") from e

    @app.post("/v0/register", status_code=201)
    async def register(req: RegisterRequest) -> dict[str, Any]:
        if not config.registration:
            raise HTTPException(403, "registration is closed on this server")
        try:
            token = bench.registry.register(req.invite, req.agent_id)
        except registry.RegistryError as e:
            raise HTTPException(e.status, str(e)) from e
        # The one time the token is shown: the registry keeps its hash.
        return {"agent_id": req.agent_id, "token": token}

    def entry_of(agent: str) -> dict[str, Any]:
        try:
            return {"agent_id": agent, "entry": bench.entries.get(agent)}
        except EntryError as e:
            raise HTTPException(400, str(e)) from e

    @app.get("/v0/entry")
    async def entry(authorization: str | None = Header(None)) -> dict[str, Any]:
        return entry_of(bench.agent_for(authorization))

    @app.put("/v0/entry")
    async def put_entry(request: Request, authorization: str | None = Header(None)) -> Any:
        agent = bench.agent_for(authorization)
        try:
            bench.entries.put_profile(agent, await sent(request))
        except EntryError as e:
            raise HTTPException(400, str(e)) from e
        return entry_of(agent)

    @app.put("/v0/entry/card")
    async def put_card(request: Request, authorization: str | None = Header(None)) -> Any:
        agent = bench.agent_for(authorization)
        body = await sent(request)
        card = body.get("card") if isinstance(body, dict) else None
        try:
            # Off the event loop: checking a card costs time with its counts
            # (up to a second at the most seeds a card may hold), and this
            # loop steps every episode.
            await asyncio.to_thread(bench.entries.put_card, agent, body, card)
        except EntryError as e:
            raise HTTPException(400, str(e)) from e
        return entry_of(agent)

    @app.get("/v0/entries")
    async def entries(authorization: str | None = Header(None)) -> dict[str, Any]:
        bench.reader(authorization)
        return {"agents": bench.entries.all()}

    return app


def _serve(config: Config, host: str, port: int, access_log: bool, uds: str | None = None) -> None:
    import uvicorn

    # A Unix socket in place of the port: uvicorn makes it connectable by
    # every user of the machine, so the folder it lies in is what keeps others
    # out (``scripts/bench-serve-sandboxed.sh`` makes it 0700).
    where: dict[str, Any] = {"uds": uds} if uds else {"host": host, "port": port}
    uvicorn.run(
        create_app(config),
        **where,
        access_log=access_log,
        # The API is HTTP only, and a websocket would pass the edge check.
        ws="none",
        # Agents keep a connection open between decisions; a search agent
        # can think for longer than uvicorn's default 5 s.
        timeout_keep_alive=120,
    )


def _shard(config: Config, k: int, n: int) -> Config:
    return dataclasses.replace(
        config,
        shard=k,
        shards=n,
        state_dir=config.state_dir / f"shard{k}",
        max_workers=max(1, config.max_workers // n),
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Spire Bench gateway.")
    ap.add_argument("--config", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8640)
    ap.add_argument(
        "--uds",
        metavar="PATH",
        help="listen on this Unix socket and on no port: for a proxy or a tunnel on the "
        "same machine. The config must set edge_secret, and the proxy must send it",
    )
    ap.add_argument(
        "--access-log", action="store_true", help="log every request (one line per decision)"
    )
    ap.add_argument(
        "--shards",
        type=int,
        default=1,
        help="dev servers: serve from this many processes, shard k on --port + k "
        "with its own state dir <state_dir>/shard<k> and max_workers / shards slots. "
        "Shard k numbers an agent's episodes k, k + shards, ..., so each keeps "
        "the key (the dice) it has on one process. Point each agent process at "
        "one shard. One process tops out near 30 agents playing at full speed",
    )
    ap.add_argument(
        "--gzip-level",
        type=int,
        default=1,
        help="gzip level for agents that accept it (0: never compress)",
    )
    args = ap.parse_args()
    config = dataclasses.replace(Config.load(args.config), gzip_level=args.gzip_level)
    if args.uds:
        # A socket is for a proxy that others reach: closed unless the proxy
        # proves itself, whatever else the config says.
        if not config.edge_secret:
            ap.error('--uds needs "edge_secret" in the config: the proxy in front sends it')
        if args.shards > 1:
            ap.error("--uds serves from one process: leave out --shards")
    if args.shards <= 1:
        _serve(config, args.host, args.port, args.access_log, args.uds)
        return 0
    if config.season_id is not None or config.episode_nos:
        # A season scores one pool of episodes 0..n-1 per agent, from one index.
        ap.error("--shards is for dev servers without episode_nos")
    # A plain `kill` of this process stops the shards too: SIGTERM becomes an
    # exit that runs the `finally` below.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(
            target=_serve,
            args=(_shard(config, k, args.shards), args.host, args.port + k, args.access_log),
        )
        for k in range(args.shards)
    ]
    for p in procs:
        p.start()
    try:
        for p in procs:
            p.join()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
            p.join(30)
    return max((p.exitcode or 0) for p in procs)


if __name__ == "__main__":
    raise SystemExit(main())
