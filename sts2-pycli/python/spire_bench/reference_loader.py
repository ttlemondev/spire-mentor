"""The reference loader: a game state from one observation, on the game DLL.

``spire-bench/LOADER.md`` says what a loader must do. This one is for agents
whose engine is the game itself: it sends the observation and a fill seed to
a headless host's ``load_public_state`` command, which sets what the
observation shows field by field and takes everything else from the fill
seed (``src/Sts2Headless/PublicStateLoader.cs``).

It loads ``combat_play`` decisions of every character. It reads
nothing but its arguments: no episode key, no recorded action, no carry. The
host it drives runs with ``STS2_KEYED_RNG=1``, never as a referee.

Needs the game: ``from spire_bench.reference_loader import ReferenceLoader``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from spire_bench.conformance import Stepped
from spire_bench.replay_loader import Host, _bare

#: The loader's own run. Each load replaces its dice by the fill seed's.
_START_KEY = hashlib.sha256(b"spire-bench reference loader").hexdigest()

#: What the loader does not rebuild of the fight's past: the enemies that
#: died or left, and this turn's hits on one of them. The rest of the history
#: is written from the view's counts and compared like any other field.
PAST = (
    "dead_enemies",
    "removed_enemies",
    "player.powered_hits_by_combat_id",
)


def start_host(character: str, ascension: int) -> Host:
    """A keyed host with a run of ``character`` at ``ascension``, ready for
    ``load_public_state``. ``character`` is the view's id (``IRONCLAD``)."""
    host = Host("keyed")
    reply = host.send(
        {
            "cmd": "start_run",
            "character": character.title(),
            "seed": "LOADER",
            "ascension": ascension,
            "rng_key": _START_KEY,
        }
    )
    if reply.get("type") == "error":
        host.close()
        raise RuntimeError(f"start_run: {reply.get('message')}")
    return host


@dataclass
class _State:
    observation: dict[str, Any]
    fill_seed: int
    view: dict[str, Any]
    digest: str
    report: list[str]


class ReferenceLoader:
    """``conformance.Loader`` on the game DLL, for combat decisions."""

    #: ``map`` is not loaded. ``legal_actions`` is the referee's list, which
    #: the projection of a host's payload does not build. The rest is the
    #: part of the fight's past the loader leaves out (``PAST``).
    omits: tuple[str, ...] = ("map", "legal_actions", *PAST)

    def __init__(self) -> None:
        self._projector = Host("referee")
        self._host: Host | None = None
        self._run: tuple[str, int] | None = None
        self._live: _State | None = None
        self._payload: dict[str, Any] = {}
        self.hosts_started = 0
        #: What each load had to change or could not match, per load.
        self.reports: list[list[str]] = []

    def close(self) -> None:
        self._projector.close()
        if self._host is not None:
            self._host.close()
            self._host = None

    def supports(self, observation: dict[str, Any]) -> bool:
        """Fights."""
        return observation.get("decision") == "combat_play"

    def watch(self, observation: dict[str, Any], carry: Any) -> Any:
        """Nothing is carried: one observation is all a combat load reads."""
        return None

    def _host_for(self, character: str, ascension: int) -> Host:
        if self._host is not None and self._run == (character, ascension):
            return self._host
        if self._host is not None:
            self._host.close()
        self._host = start_host(character, ascension)
        self.hosts_started += 1
        self._run = (character, ascension)
        return self._host

    def _project(self, payload: dict[str, Any]) -> dict[str, Any]:
        reply = self._projector.send({"cmd": "referee_project", "payload": payload})
        return json.loads(reply["view"])

    def _materialize(self, observation: dict[str, Any], fill_seed: int) -> _State:
        host = self._host_for(
            observation["player"]["character"], observation["context"]["ascension"]
        )
        reply = host.send(
            {"cmd": "load_public_state", "observation": observation, "fill_seed": fill_seed}
        )
        if reply.get("type") != "decision":
            raise RuntimeError(f"load_public_state: {reply.get('message') or reply}")
        report = reply.pop("load_report", [])
        dice = reply.pop("load_dice", "")
        hidden = {
            "dice": dice,
            "draw_order": _bare(reply.get("draw_pile") or []),
            "moves": [line for line in report if line.startswith("move of ")],
        }
        digest = hashlib.sha256(json.dumps(hidden, sort_keys=True).encode()).hexdigest()
        state = _State(observation, fill_seed, self._project(reply), digest, report)
        self._live, self._payload = state, reply
        return state

    def load(self, observation: dict[str, Any], fill_seed: int, carry: Any) -> tuple[_State, Any]:
        state = self._materialize(observation, fill_seed)
        self.reports.append(state.report)
        return state, None

    def project(self, state: _State) -> dict[str, Any]:
        return state.view

    def hidden(self, state: _State) -> str:
        return state.digest

    def step(self, state: _State, action: dict[str, Any]) -> Stepped | None:
        if self._live is not state:
            # A later load took the host. A state is its observation and its
            # fill seed and nothing else, so loading it again gives it back.
            again = self._materialize(state.observation, state.fill_seed)
            if (again.view, again.digest) != (state.view, state.digest):
                raise RuntimeError("loading the same observation and fill seed gave another state")
        assert self._host is not None
        before = self._payload
        self._live = None
        reply = self._host.send(
            {"cmd": "action", "action": action["action"], "args": action.get("args") or {}}
        )
        if reply.get("type") != "decision" or reply.get("decision") != "combat_play":
            # The step left the fight or opened a choice: the host cannot load over that.
            self._host.close()
            self._host = None
        if reply.get("type") != "decision":
            return None
        return Stepped(self._project(reply), random=_used_the_sample(before, reply))


def _untexted(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The cards without their text. A counted card's text follows the fight
    wherever the card lies: a Helix Drill in the draw pile reads one hit more
    after each energy spent, and no card moved."""
    return [{k: v for k, v in card.items() if k != "description"} for card in _bare(cards)]


def _used_the_sample(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Whether a step consumed hidden state the fill seed decided: a random
    draw (any stream's counter moved), or a card that left the draw pile from
    below the positions the observation showed as known."""
    if before.get("rng") != after.get("rng"):
        return True
    was, now = _untexted(before.get("draw_pile") or []), _untexted(after.get("draw_pile") or [])
    if was == now:
        return False
    drawn = len(was) - len(now)
    known = len(before.get("draw_pile_top") or [])
    return not (0 < drawn <= known and was[drawn:] == now)
