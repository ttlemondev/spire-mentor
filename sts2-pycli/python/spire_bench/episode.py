"""One episode: its worker, sequence numbers, deadlines, outcome and transcript.

Rules (``spire-bench/PROTOCOL.md``, "Gateway"):

* Every observation carries ``seq``. An action names the ``seq`` it answers.
  Resending the last applied action returns the same reply; any other stale
  ``seq`` is refused. There is no rewind.
* An action the host refuses leaves the decision and ``seq`` unchanged. After
  ``max_invalid`` refusals in a row the episode is lost.
* No action within ``decision_deadline`` seconds, or no finish within
  ``run_deadline``, loses the episode.
* A fight that reaches round ``max_rounds + 1`` loses the episode
  (``stalemate``). The game has no round limit, and a deck that can only
  block against an enemy it cannot kill never ends. ``None`` means no cap.
* A host that fails to start, or a gateway restart, voids the episode: the
  referee failed and the agent could not have caused it.
* A ``referee_fault`` (a draw that bypassed the keyed generator) or a host
  that dies while applying the agent's action LOSES the episode
  (``referee_fault_during_action``, ``worker_error_during_action``). Voiding
  it would let an agent that found a crashing action wipe a run it is losing.
  The end row records the triggering command, so an operator can review it.

The transcript is append-only JSONL: a header, one line per command with the
sha256 of the reply, and an end line with the outcome and the fingerprint
(``spire_bench.chain``: the header's identity, every reply, and the trigger
of a host failure). The episode key is not in it; it is revealed
with the season key.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from spire_bench.chain import add_reply, add_trigger, digest, new_chain
from spire_bench.protocol import PROTOCOL_VERSION, STANDARD, VIEW_VERSION
from spire_bench.worker import RefereeWorker, WorkerError

RUNNING = "running"
WON = "won"
LOST = "lost"
VOID = "void"


@dataclass
class Limits:
    decision_deadline: float = 600.0
    run_deadline: float = 6 * 3600.0
    max_invalid: int = 20
    max_rounds: int | None = 100


def past_round_cap(reply: dict[str, Any], max_rounds: int | None) -> bool:
    """Whether ``reply`` is a combat turn past the round cap.

    Only ``combat_play`` carries ``round``, and every round has one, so the
    first such reply is the first turn of round ``max_rounds + 1``.
    """
    return (
        max_rounds is not None
        and reply.get("decision") == "combat_play"
        and int(reply.get("round") or 0) > max_rounds
    )


def _digest(reply: dict[str, Any]) -> str:
    """Protocol 0.2's reply digest: sha256 of the canonical JSON."""
    return digest(reply)


def reply_digest(protocol: str, reply: dict[str, Any], raw: bytes) -> str:
    """The receipt digest of one host reply under ``protocol``.

    0.3 hashes the reply line the host sent (the engine hash pins the host,
    so a replay sends the same bytes); 0.2 hashed a sorted re-encoding,
    which cost the gateway more than any other step of a decision.
    """
    if protocol == "0.2":
        return _digest(reply)
    return hashlib.sha256(raw).hexdigest()


@dataclass
class Episode:
    episode_id: str
    agent_id: str
    episode_no: int
    character: str
    ascension: int
    label: str
    limits: Limits
    transcript_path: Path
    season_id: str | None = None
    #: ``standard`` or ``dread``; only a Dread run names it in its header and
    #: ``start_run`` (``chain.OPTIONAL_IDENTITY_FIELDS``).
    game_mode: str = STANDARD
    worker: RefereeWorker | None = None
    seq: int = 0
    observation: dict[str, Any] | None = None
    status: str = RUNNING
    reason: str | None = None
    started_at: float = field(default_factory=time.time)
    decided_at: float = field(default_factory=time.time)
    invalid_streak: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _chain: Any = None
    _last: tuple[int, dict[str, Any]] | None = None
    _fh: Any = None
    observation_raw: bytes | None = None

    # ── transcript ──────────────────────────────────────────────────────────
    def _write(self, row: dict[str, Any]) -> None:
        # One handle for the episode's life, flushed per row: reopening the
        # file for every decision cost the gateway a few percent of its CPU.
        if self._fh is None:
            self._fh = open(self.transcript_path, "a", encoding="utf-8")
        self._fh.write(json.dumps(row, sort_keys=True) + "\n")
        self._fh.flush()
        if row.get("type") == "end":
            self._fh.close()
            self._fh = None

    def _record(self, cmd: dict[str, Any], reply: dict[str, Any], raw: bytes) -> None:
        d = reply_digest(PROTOCOL_VERSION, reply, raw)
        add_reply(self._chain, d)
        row = {"type": "command", "cmd": cmd, "reply_sha256": d, "t": time.time()}
        if cmd.get("cmd") == "start_run" and self.worker is not None:
            # 0.3 hashes reply bytes; a replay on another runtime may differ.
            row["host_runtime"] = getattr(self.worker, "runtime", None)
        self._write(row)

    @property
    def fingerprint(self) -> str:
        return self._chain.hexdigest() if self._chain is not None else ""

    # ── lifecycle ───────────────────────────────────────────────────────────
    def open_transcript(self, game_version: str, engine: str) -> None:
        """Writes the header and seeds the reply chain with its identity.

        Called before the worker is spawned, so a start-up failure still
        leaves a transcript that says which episode failed.
        """
        header = {
            "type": "header",
            "protocol": PROTOCOL_VERSION,
            "episode_id": self.episode_id,
            "agent_id": self.agent_id,
            "episode_no": self.episode_no,
            "character": self.character,
            "ascension": self.ascension,
            "label": self.label,
            "game_version": game_version,
            "engine_hash": engine,
            "view_version": VIEW_VERSION,
            "limits": {
                "decision_deadline": self.limits.decision_deadline,
                "run_deadline": self.limits.run_deadline,
                "max_invalid": self.limits.max_invalid,
                **(
                    {"max_rounds": self.limits.max_rounds}
                    if self.limits.max_rounds is not None
                    else {}
                ),
            },
            "season_id": self.season_id,
            "t": time.time(),
        }
        if self.game_mode != STANDARD:
            header["game_mode"] = self.game_mode
        self._chain = new_chain(header)
        self._write(header)

    async def start(self, worker: RefereeWorker, key_hex: str) -> None:
        self.worker = worker
        cmd = {
            "cmd": "start_run",
            "character": self.character,
            "ascension": self.ascension,
            "seed": self.label,
            "act1": "roll",
        }
        if self.game_mode != STANDARD:
            cmd["game_mode"] = self.game_mode
        try:
            reply, raw = await worker.send_raw({**cmd, "rng_key": key_hex})
        except WorkerError as exc:
            await self.finish(VOID, "worker_error", detail=str(exc))
            return
        self._record(cmd, reply, raw)
        await self._accept(reply, None, raw)

    async def _accept(
        self, reply: dict[str, Any], trigger: dict[str, Any] | None, raw: bytes
    ) -> None:
        kind = reply.get("type")
        if kind != "decision":
            what = "referee_fault" if kind == "referee_fault" else "unexpected_reply"
            if trigger is None:
                await self.finish(VOID, what, detail=str(reply)[:500])
            else:
                await self.finish(
                    LOST, f"{what}_during_action", trigger=trigger, detail=str(reply)[:500]
                )
            return
        self.observation, self.observation_raw = reply, raw
        self.decided_at = time.time()
        if reply.get("decision") == "game_over":
            await self.finish(WON if reply.get("victory") else LOST, "game_over")
        elif past_round_cap(reply, self.limits.max_rounds):
            await self.finish(LOST, "stalemate")

    async def finish(
        self,
        status: str,
        reason: str,
        *,
        trigger: dict[str, Any] | None = None,
        detail: str | None = None,
        failure: str | None = None,
    ) -> None:
        if self.status != RUNNING:
            return
        self.status, self.reason = status, reason
        obs = self.observation or {}
        extra: dict[str, Any] = {}
        if trigger is not None:
            extra["trigger"] = trigger
        if detail is not None:
            extra["detail"] = detail
        if failure is not None:
            extra["failure"] = failure
        self._write(
            {
                **extra,
                "type": "end",
                "status": status,
                "reason": reason,
                "victory": status == WON,
                "act": obs.get("act"),
                "floor": obs.get("floor"),
                "seq": self.seq,
                "fingerprint": self.fingerprint,
                "world_errors": self.worker.world_errors if self.worker else 0,
                "t": time.time(),
            }
        )
        if self.worker is not None:
            await self.worker.close()

    # ── one action ──────────────────────────────────────────────────────────
    def view(self) -> dict[str, Any]:
        # `fingerprint` is the agent's receipt: the head of the reply chain the
        # transcript must reproduce. An agent that keeps the last one can check
        # its published transcript was not cut short or relabelled.
        out: dict[str, Any] = {
            "episode_id": self.episode_id,
            "seq": self.seq,
            "status": self.status,
            "fingerprint": self.fingerprint,
        }
        if self.observation is not None:
            out["observation"] = self.observation
        if self.status != RUNNING:
            out["outcome"] = {"status": self.status, "reason": self.reason}
        return out

    def encode(self, view: dict[str, Any]) -> bytes:
        """``view`` as JSON bytes, the observation spliced in as the host sent it.

        A view's observation is always the episode's current one (nothing
        moves it but a step, which makes a new view), so its raw line is
        forwarded instead of re-encoding the parsed reply.
        """
        obs = view.get("observation")
        if obs is None or obs is not self.observation or self.observation_raw is None:
            return json.dumps(view).encode()
        rest = {k: v for k, v in view.items() if k != "observation"}
        head = json.dumps(rest).encode()
        return head[:-1] + b', "observation": ' + self.observation_raw + b"}"

    async def step(self, seq: int, action: str, args: dict[str, Any] | None) -> dict[str, Any]:
        async with self.lock:
            if self._last is not None and seq == self._last[0]:
                return self._last[1]  # idempotent resend of the last applied action
            if self.status != RUNNING:
                return {**self.view(), "error": {"code": "episode_over"}}
            if seq != self.seq:
                return {**self.view(), "error": {"code": "stale_seq"}}
            assert self.worker is not None
            cmd: dict[str, Any] = {"cmd": "action", "action": action}
            if args:
                cmd["args"] = args
            try:
                reply, raw = await self.worker.send_raw(cmd)
            except WorkerError as exc:
                # The trigger joins the chain, so the agent's last receipt
                # covers the action the referee blames.
                add_trigger(self._chain, cmd)
                await self.finish(
                    LOST,
                    "worker_error_during_action",
                    trigger=cmd,
                    detail=str(exc),
                    failure=exc.kind,
                )
                return self.view()
            self._record(cmd, reply, raw)
            if reply.get("type") == "error":
                self.invalid_streak += 1
                if self.invalid_streak >= self.limits.max_invalid:
                    await self.finish(LOST, "invalid_actions")
                    return self.view()
                return {**self.view(), "error": {"code": reply.get("code", "invalid")}}
            self.invalid_streak = 0
            applied = self.seq
            self.seq += 1
            await self._accept(reply, cmd, raw)
            out = self.view()
            self._last = (applied, out)
            return out

    async def check_deadlines(self, now: float) -> None:
        if self.status != RUNNING or self.lock.locked():
            return
        if now - self.decided_at > self.limits.decision_deadline:
            await self.finish(LOST, "decision_deadline")
        elif now - self.started_at > self.limits.run_deadline:
            await self.finish(LOST, "run_deadline")
