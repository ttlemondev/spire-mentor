"""Recordings for the conformance suite, and its control loader.

``record_episode`` and ``record_transcript`` produce a recording
(``spire_bench.conformance.Step`` rows) from a referee host: the first plays
a policy, the second replays a revealed transcript with its episode key.

:class:`ReplayLoader` is a **control**, not a loader anyone should use. It
does not build a state from the observation: it holds the episode key and
replays the recorded actions on a keyed host (``STS2_KEYED_RNG=1``: the
referee's dice, the full state, every command) up to the decision asked for.
So its state is the referee's own, and what the suite says about it tests
the suite:

* as it is, it must pass round trip and one step, and fail resample (its
  hidden state ignores the fill seed);
* with ``shuffle``, it reorders the draw pile from the fill seed within the
  positions the observation fixes. Round trip must still pass, resample must
  pass, and one step must pass on what the manifest does not call random.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import sts2_client

from spire_bench.conformance import Step, Stepped

Policy = Callable[[dict[str, Any]], dict[str, Any] | None]


class Host:
    """A headless host process: ``mode`` is ``referee`` or ``keyed``."""

    def __init__(self, mode: str) -> None:
        env = os.environ.copy()
        for name in ("STS2_REFEREE", "STS2_REFEREE_DIAG", "STS2_KEYED_RNG"):
            env.pop(name, None)
        if mode == "referee":
            env["STS2_REFEREE"] = "1"
            env["STS2_REFEREE_DIAG"] = "1"  # referee_project
        elif mode == "keyed":
            env["STS2_KEYED_RNG"] = "1"
        else:
            raise ValueError(mode)
        self.proc = subprocess.Popen(
            sts2_client.headless_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
            cwd=sts2_client.REPO_ROOT,
        )
        self.ready = self._read()

    def _read(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("EOF from game process")
            if line.startswith("{"):
                return json.loads(line)

    def send(self, cmd: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(cmd) + "\n")
        self.proc.stdin.flush()
        return self._read()

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait()


def _command(action: dict[str, Any]) -> dict[str, Any]:
    return {"cmd": "action", "action": action["action"], "args": action.get("args") or {}}


def record_episode(
    start: dict[str, Any], policy: Policy, max_decisions: int = 10_000
) -> list[Step]:
    """Plays ``policy`` on a referee host from ``start`` (a ``start_run``
    command with its ``rng_key``) and returns the recording. ``policy`` maps
    an observation to ``{"action", "args"}``, or None to stop."""
    host = Host("referee")
    try:
        obs = host.send(start)
        steps: list[Step] = []
        while obs.get("type") == "decision" and len(steps) < max_decisions:
            action = None if obs.get("decision") == "game_over" else policy(obs)
            if action is None:
                break
            reply = host.send(_command(action))
            if reply.get("type") == "error":
                raise RuntimeError(f"the referee refused {action}: {reply.get('message')}")
            steps.append(Step(obs, {"action": action["action"], "args": action.get("args") or {}}))
            obs = reply
        if obs.get("type") == "decision":
            steps.append(Step(obs, None))
        return steps
    finally:
        host.close()


def record_transcript(path: str | Path, key_hex: str) -> tuple[dict[str, Any], list[Step]]:
    """``(start command, recording)`` of a revealed transcript: its commands
    replayed on a referee host with the episode key. A command the referee
    refused left the decision as it was, so it is no step."""
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    commands = [row["cmd"] for row in rows if row.get("type") == "command"]
    if not commands or commands[0].get("cmd") != "start_run":
        raise ValueError("the transcript does not begin with start_run")
    start = {**commands[0], "rng_key": key_hex}
    host = Host("referee")
    try:
        obs = host.send(start)
        steps: list[Step] = []
        for cmd in commands[1:]:
            reply = host.send(cmd)
            if reply.get("type") != "decision":
                continue
            steps.append(Step(obs, {"action": cmd["action"], "args": cmd.get("args") or {}}))
            obs = reply
        steps.append(Step(obs, None))
        return start, steps
    finally:
        host.close()


class _Seat:
    """A keyed host at one decision of the recording. ``pristine`` is the
    referee's own state there; ``order`` is the draw order the host holds
    now (None: the referee's)."""

    def __init__(self, host: Host, position: int, pristine: dict[str, Any]) -> None:
        self.host = host
        self.position = position
        self.pristine = pristine
        self.order: list[str] | None = None
        # The draw pile as the host holds it now, top first.
        self.pile: list[dict[str, Any]] = list(pristine.get("draw_pile") or [])
        self.spent = False
        # The referee's own state one decision on, when a step kept to it.
        self.after: dict[str, Any] | None = None


@dataclass
class _State:
    seat: _Seat
    order: list[str] | None
    view: dict[str, Any]
    digest: str


def _ids(cards: list[dict[str, Any]]) -> list[str]:
    return [str(card["id"]).removeprefix("CARD.") for card in cards]


#: What a pile card carries that is not the card: its place, and the marks
#: of this turn's plays (view 0.6). Another card's play takes a mark off a
#: card that lies in the draw pile (it stops being the turn's last Attack),
#: and that is no draw.
_NOT_THE_CARD = frozenset({"index", "played_this_turn", "last_attack_played_this_turn"})


def _bare(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in card.items() if k not in _NOT_THE_CARD} for card in cards]


def _reordered(cards: list[dict[str, Any]], order: list[str]) -> list[dict[str, Any]]:
    """``cards`` after the host's ``set_draw_order``: each id takes the first
    card of that id still unplaced."""
    left, out = list(cards), []
    for card_id in order:
        match = next((c for c in left if _ids([c])[0].lower() == card_id.lower()), None)
        if match is not None:
            out.append(match)
            left.remove(match)
    return [{**card, "index": i} for i, card in enumerate(out + left)]


class ReplayLoader:
    """The control loader: see the module docstring. Call :meth:`close`.

    A host takes about two seconds to start, so one host walks the recording
    and is reused wherever its state is still the referee's: after a step
    from the referee's own draw order, or once a reordered pile nobody drew
    from is put back exactly.
    """

    omits = ("map", "legal_actions")

    def __init__(
        self, start: dict[str, Any], recording: list[Step], *, shuffle: bool = False
    ) -> None:
        self.start = start
        self.actions = [step.action for step in recording]
        self.shuffle = shuffle
        self.hosts_started = 0
        self._projector = Host("referee")
        self._seat: _Seat | None = None

    def close(self) -> None:
        self._projector.close()
        self._drop()

    def _drop(self) -> None:
        if self._seat is not None:
            self._seat.host.close()
            self._seat = None

    def supports(self, observation: dict[str, Any]) -> bool:
        return observation.get("decision") != "game_over"

    def watch(self, observation: dict[str, Any], carry: Any) -> Any:
        return (carry or 0) + 1

    # ── a host at a decision ────────────────────────────────────────────────

    def _restore(self, seat: _Seat) -> bool:
        """Puts the referee's draw order back. False if the pile is not
        exactly the referee's again (two copies of a card differ, or a step
        changed a card in it)."""
        original = seat.pristine.get("draw_pile") or []
        self._order(seat, _ids(original))
        if _bare(seat.pile) != _bare(original):
            return False
        seat.order = None
        return True

    def _order(self, seat: _Seat, order: list[str]) -> None:
        reply = seat.host.send({"cmd": "set_draw_order", "cards": order})
        if reply.get("type") != "ok":
            raise RuntimeError(f"set_draw_order: {reply}")
        seat.pile = _reordered(seat.pile, order)
        seat.order = order

    def _seat_at(self, position: int) -> _Seat:
        seat, self._seat = self._seat, None
        if seat is not None:
            if seat.spent:
                payload, at = seat.after, seat.position + 1
            elif seat.order is not None:
                payload, at = (seat.pristine if self._restore(seat) else None), seat.position
            else:
                payload, at = seat.pristine, seat.position
            if payload is None or at > position:
                seat.host.close()
                seat = None
            else:
                seat = _Seat(seat.host, at, payload)
        if seat is None:
            host = Host("keyed")
            self.hosts_started += 1
            seat = _Seat(host, 0, host.send(self.start))
        while seat.position < position:
            action = self.actions[seat.position]
            assert action is not None
            payload = seat.host.send(_command(action))
            if payload.get("type") != "decision":
                seat.host.close()
                raise RuntimeError(f"the keyed host left the recording at {action}: {payload}")
            seat = _Seat(seat.host, seat.position + 1, payload)
        return seat

    def _sampled_order(self, seat: _Seat, fill_seed: int) -> list[str] | None:
        """The draw pile reordered from the fill seed, keeping the positions
        the view shows; None when the observation leaves nothing open."""
        if not self.shuffle or seat.pristine.get("decision") != "combat_play":
            return None
        view = self.project_payload(seat.pristine)
        pile = _ids(seat.pristine.get("draw_pile") or [])
        top = len(view.get("draw_pile_top") or [])
        bottom = len(view.get("draw_pile_bottom") or [])
        free = pile[top : len(pile) - bottom]
        if len(free) < 2:
            return None
        random.Random(fill_seed).shuffle(free)
        return pile[:top] + free + pile[len(pile) - bottom :]

    def _apply(self, seat: _Seat, order: list[str]) -> dict[str, Any]:
        """The referee's state with the draw pile in ``order``."""
        self._order(seat, order)
        return {**seat.pristine, "draw_pile": seat.pile}

    # ── the loader ──────────────────────────────────────────────────────────

    def load(self, observation: dict[str, Any], fill_seed: int, carry: Any) -> tuple[_State, int]:
        position = carry or 0
        seat = self._seat
        if seat is None or seat.spent or seat.position != position:
            seat = self._seat_at(position)
        self._seat = seat
        order = self._sampled_order(seat, fill_seed)
        payload = seat.pristine if order is None else self._apply(seat, order)
        secret = {"rng": payload.get("rng"), "draw_order": _bare(payload.get("draw_pile") or [])}
        digest = hashlib.sha256(json.dumps(secret, sort_keys=True).encode()).hexdigest()
        return _State(seat, order, self.project_payload(payload), digest), position + 1

    def project_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        reply = self._projector.send({"cmd": "referee_project", "payload": payload})
        return json.loads(reply["view"])

    def project(self, state: _State) -> dict[str, Any]:
        return state.view

    def hidden(self, state: _State) -> str:
        return state.digest

    def step(self, state: _State, action: dict[str, Any]) -> Stepped | None:
        seat = state.seat
        if seat.spent or seat is not self._seat:
            raise RuntimeError("the state was already stepped, or a later load replaced it")
        if state.order is not None and seat.order != state.order:
            self._apply(seat, state.order)  # a resample left another order on the host
        reply = seat.host.send(_command(action))
        seat.spent = True
        if reply.get("type") != "decision":
            return None
        seat.pile = list(reply.get("draw_pile") or [])
        # A step that touched the pile this loader reordered used its sample.
        same_cards = sorted(map(json.dumps, _bare(seat.pile))) == sorted(
            map(json.dumps, _bare(seat.pristine.get("draw_pile") or []))
        )
        drew = not same_cards or action["action"] == "end_turn"
        if state.order is None:
            seat.after = reply
        elif not drew and self._restore(seat):
            seat.after = {**reply, "draw_pile": seat.pile}
        return Stepped(self.project_payload(reply), random=state.order is not None and drew)
