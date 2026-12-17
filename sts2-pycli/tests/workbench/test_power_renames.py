"""The Rust view names a power as the C# build it plays does (GH #2144).

v0.113.0 renamed ``AmbergrisPower`` to ``ExtraTurnPower``. The engine keeps
``AMBERGRIS`` on every build, so on v0.113.0+ the Rust view showed
``AMBERGRIS`` / "Ambergris" where the C# host shows ``EXTRA_TURN`` / "Extra
Turn" (4 of 100 Spire Bench Dread replays on v0.114.0 split on it).
"""

from __future__ import annotations

import pytest

pytest.importorskip("sts2_rs", reason="rust backend requires the sts2_rs extension")

import sts2_rs
from test_effective_display import DEFEND, _wire
from workbench.backends.rust_game import build_combat_view, power_renames


def _view(game_version: str) -> dict:
    wire = _wire(
        player_powers=[{"name": "AMBERGRIS", "amount": 1}],
        enemy_powers=[],
        hand=[DEFEND],
    )
    wire["game_version"] = game_version
    cs = sts2_rs.state_from_dict(wire)
    assert cs.game_version == game_version
    legal = [{"action": "play", "card_index": 0, "target_index": None}]
    return build_combat_view(cs, "Necrobinder", legal=legal)


def _extra_turn(view: dict) -> dict:
    (power,) = view["player_powers"]
    return power


@pytest.mark.parametrize("game_version", ["v0.113.0", "v0.114.0", "v0.115.0"])
def test_a_v0113_view_shows_extra_turn(game_version: str) -> None:
    power = _extra_turn(_view(game_version))
    assert power["id"] == "EXTRA_TURN"
    assert power["name"] == "Extra Turn"
    assert power["amount"] == 1


def test_a_v0111_view_keeps_ambergris() -> None:
    power = _extra_turn(_view("v0.111.0"))
    assert power["id"] == "AMBERGRIS"
    assert power["name"] == "Ambergris"


def test_the_renamed_power_round_trips_through_the_hint_adapter() -> None:
    """The search rebuilds the engine's power from the C# name."""
    from sts2_hint import adapter

    view = _view("v0.114.0")
    view["game_version"] = "v0.114.0"
    rebuilt = sts2_rs.state_from_dict(adapter.translate(view, character="Necrobinder"))
    powers = sts2_rs.state_to_dict(rebuilt)["player"]["powers"]
    assert [(p["name"], p["amount"]) for p in powers] == [("AMBERGRIS", 1)]


def test_power_renames_start_at_their_build() -> None:
    assert power_renames(None) == {}
    assert power_renames("v0.107.1") == {}
    assert power_renames("v0.111.0") == {}
    assert power_renames("v0.113.1") == {"AMBERGRIS": "EXTRA_TURN"}
