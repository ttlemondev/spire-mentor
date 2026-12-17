"""The reference loader on powers that leave with the enemy that cast them
(GH #2185).

Hex leaves the player when the knight that applied it dies, and Dampen when
its last caster does, giving the cards back the upgrades it took. With three
knights on the board the view has to say which one, or a loaded fight keeps
both debuffs for good.
"""

from __future__ import annotations

import copy
import itertools
from typing import Any

import pytest
import sts2_client
from loader_fights import rigged_fight
from spire_bench import conformance as cf

pytestmark = pytest.mark.skipif(
    sts2_client.GAME_VERSION < "v0.111.0", reason="the reference loader is built from v0.111.0"
)

#: Upgraded attacks, so that Dampen has upgrades to take and the knights die
#: within a few turns. No card draws or opens a choice.
DECK = [
    *["BLUDGEON+1"] * 3,
    *["TWIN_STRIKE+1"] * 3,
    *["UPPERCUT+1"] * 2,
    *["IRON_WAVE+1"] * 3,
    *["THUNDERCLAP+1"] * 2,
    *["STRIKE_IRONCLAD+1"] * 4,
    *["DEFEND_IRONCLAD"] * 2,
    *["HEMOKINESIS+1"] * 2,
    "STRIKE_IRONCLAD",
]

PILES = ("hand", "draw_pile", "discard_pile", "exhaust_pile")


def _powers(observation: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["id"]: p for p in observation.get("player_powers") or []}


def _left_with_its_caster(recording: list[cf.Step]) -> set[str]:
    """The player's powers that left in the step in which the enemy the view
    named as their source died."""
    left: set[str] = set()
    for step, after in itertools.pairwise(recording):
        alive = {e["combat_id"] for e in after.observation["enemies"]}
        for power_id, power in _powers(step.observation).items():
            source = {power.get("applied_by"), *(power.get("casters") or [])} - {None}
            if source and not source & alive and power_id not in _powers(after.observation):
                left.add(power_id)
    return left


def _knights_fight(decisions: int) -> list[cf.Step]:
    return rigged_fight("IRONCLAD", DECK, "l", decisions, "KNIGHTS_ELITE")


@pytest.mark.oracle
def test_hex_and_dampen_leave_a_loaded_fight_with_the_knight_that_cast_them():
    from spire_bench.reference_loader import ReferenceLoader

    recording = _knights_fight(60)
    missing = {"HEX_POWER", "DAMPEN_POWER"} - _left_with_its_caster(recording)
    assert not missing, f"no caster of {sorted(missing)} dies in this fight: pick another seed"
    dampened = [
        card
        for step in recording
        for pile in PILES
        for card in step.observation.get(pile) or []
        if card.get("dampened")
    ]
    assert dampened and not any(card.get("upgraded") for card in dampened)

    loader = ReferenceLoader()
    try:
        report = cf.check(
            loader, recording, schema=cf.load_schema(sts2_client.GAME_VERSION), resample_every=6
        )
    finally:
        loader.close()
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}, summary
    assert report.loaded == len(recording) and report.stepped >= 20, summary
    notes = [
        line
        for lines in loader.reports
        for line in lines
        if line.startswith(("power", "dampened")) and "on the board" in line
    ]
    assert notes == [], "the loader could not place a power's source"


@pytest.mark.oracle
def test_a_source_the_board_does_not_have_is_reported_and_not_guessed():
    from spire_bench.reference_loader import ReferenceLoader

    recording = _knights_fight(60)
    observation = copy.deepcopy(
        next(
            step.observation
            for step in recording
            if {"HEX_POWER", "DAMPEN_POWER"} <= set(_powers(step.observation))
        )
    )
    powers = _powers(observation)
    powers["HEX_POWER"]["applied_by"] = 77
    powers["DAMPEN_POWER"]["casters"] = [78]
    loader = ReferenceLoader()
    try:
        state, _ = loader.load(observation, 1, None)
        loaded = _powers(loader.project(state))
        assert "applied_by" not in loaded["HEX_POWER"]
        assert "casters" not in loaded["DAMPEN_POWER"]
        told = [line for line in state.report if "on the board" in line]
        assert len(told) == 2 and "enemy 77" in told[0] and "caster 78" in told[1], told
    finally:
        loader.close()


@pytest.mark.oracle
def test_a_plain_hosts_payload_does_not_name_a_powers_source(game):
    """The default payload feeds the parity fixtures and the PPO encoder, so
    what the view added is in the keyed and the referee's payload only."""
    game.start(seed="PLAIN", character="Ironclad")
    reply = game.send({"cmd": "set_player", "hp": 900, "max_hp": 900, "deck": DECK})
    assert reply.get("type") != "error", reply
    state = game.send({"cmd": "enter_room", "type": "combat", "encounter": "KNIGHTS_ELITE"})
    for _ in range(8):
        if {"HEX_POWER", "DAMPEN_POWER"} <= set(_powers(state)):
            break
        state = game.send({"cmd": "action", "action": "end_turn", "args": {}})
    assert {"HEX_POWER", "DAMPEN_POWER"} <= set(_powers(state)), "the knights cast neither"
    assert not [p for p in state["player_powers"] if "applied_by" in p or "casters" in p]
    assert not [p for e in state["enemies"] for p in e.get("powers") or [] if "applied_by" in p]
    assert not [c for pile in PILES for c in state.get(pile) or [] if "dampened" in c]
