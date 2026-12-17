"""A play the referee refuses no longer loses the run (Seeking Edge's Sovereign Blade).

Seeking Edge makes Sovereign Blade hit ALL enemies (``target_type``
``AllEnemies``), but the engine still ranks the play with a target. The plain
host ignored the stray ``target_index``; the referee refuses it, and the
session loop's ``proceed`` after the refusal was refused too, 20 times in a
row: lost by ``invalid_actions`` (18 of 500 Regent referee episodes).
"""

from __future__ import annotations

from typing import Any

from bench_agents.referee_game import RefereeGame
from headless_eval import _takes_target


def test_only_an_any_enemy_card_takes_a_target():
    assert _takes_target({"target_type": "AnyEnemy"})
    assert not _takes_target({"target_type": "AllEnemies"})
    assert not _takes_target({"target_type": "Self"})
    assert not _takes_target({"target_type": "None"})
    # A wire without the field keeps the target, as before.
    assert _takes_target({})


class _Bench:
    """The gateway: one fight decision, and every step refused."""

    def __init__(self) -> None:
        self.steps: list[dict[str, Any]] = []

    def info(self) -> dict[str, Any]:
        return {"game_version": "v0.111.0"}

    def _view(self, **extra: Any) -> dict[str, Any]:
        obs = {
            "type": "decision",
            "decision": "combat_play",
            "legal_actions": [
                {"action": "play_card", "args": {"card_index": 0}},
                {"action": "end_turn"},
            ],
        }
        return {"episode_id": "SB-x-0", "seq": 7, "status": "running", "observation": obs, **extra}

    def start(
        self, character: str, ascension: int, count: int = 1, game_mode: str = "standard"
    ) -> list[dict[str, Any]]:
        return [self._view()]

    def step(self, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self.steps.extend(actions)
        return [self._view(error={"code": "illegal_action"})]


def test_a_proceed_the_decision_does_not_list_is_not_sent():
    bench = _Bench()
    game = RefereeGame(bench)  # type: ignore[arg-type]
    first = game.start("Regent", ascension=10)
    refused = game.act("play_card", card_index=0, target_index=0)
    assert refused["type"] == "error"
    again = game.act("proceed")
    # The standing decision comes back, and only the refused play reached the referee.
    assert again["decision"] == first["decision"]
    assert again["legal_actions"] == first["legal_actions"]
    assert [s["action"] for s in bench.steps] == ["play_card"]
