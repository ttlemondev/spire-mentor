"""The reference loader on the Fool: arrows and melody (GH #2177).

Random play from the Fool's starter deck shoots its one arrow and gets it
back, and that is all: no second slot, never two arrows in one enemy, no
melody card. So these fights are played with a rigged deck on a keyed host,
recorded through the view, and given to the conformance suite like any other
recording.
"""

from __future__ import annotations

import copy
import itertools
import random
from typing import Any

import pytest
import sts2_client
from loader_fights import rigged_fight
from spire_bench import conformance as cf

pytestmark = pytest.mark.skipif(
    sts2_client.GAME_VERSION < "v0.113.0", reason="the Fool is in the game from v0.113.0"
)

#: Slots (Quiver), shots, the cards that take arrows back out, melody cards
#: of one, two and three notes, and the powers that count arrows or notes.
#: None of them opens a choice, which would end the recording.
DECK = [
    *["QUIVER"] * 2,
    *["QUICK_SHOT"] * 2,
    "REPEAT_SHOT",
    "HEAVY_SHOT",
    "RAIN_SHOT",
    "TRICK_SHOT",
    "RECALL",
    "WREST",
    "UPROOT",
    "NAIL",
    "EPIC_RETRIEVAL",
    "BOW_SMACK",
    "KI_HOP",
    "CHO_KI",
    "KI_WHIP",
    "WAH_SWEEP",
    "WAH_CHO",
    "WAH_CHO_KI",
    "CHO_FIRM",
    "WAH_TOUCH",
    "KI_REST",
    "YAH",
    "MOTIF",
    "EXPLOSIVE_ARROWS",
    "SERRATED_ARROWS",
    "WHISTLING_ARROWS",
    "ENCORE",
    "QUIETUS",
]


def _fool_fight(seed: str, decisions: int, encounter: str) -> list[cf.Step]:
    """A Fool fight with ``DECK`` against ``encounter``, random legal plays."""
    return rigged_fight("FOOL", DECK, seed, decisions, encounter)


def _out(observation: dict[str, Any]) -> int:
    return sum(slot["status"] != "Retrieved" for slot in observation.get("arrows") or [])


def _stuck(observation: dict[str, Any]) -> dict[int, list[int]]:
    return {e["combat_id"]: e.get("arrows") or [] for e in observation["enemies"]}


def _covered(recording: list[cf.Step]) -> set[str]:
    """What of the arrows and the melody the fight passed through."""
    seen: set[str] = set()
    for step, after in itertools.pairwise(recording):
        was, now = step.observation, after.observation
        if len(was.get("arrows") or []) > 1:
            seen.add("a second slot")
        if any(len(arrows) > 1 for arrows in _stuck(was).values()):
            seen.add("two arrows in one enemy")
        melody = was["player"].get("melody_plays_this_turn") or []
        if len(melody) > 1:
            seen.add("two melody plays in a turn")
        if any(len(notes) > 3 for notes in melody):
            seen.add("a card of several notes")
        if step.action and step.action["action"] == "play_card":
            if _out(now) > _out(was):
                seen.add("a shot that stuck")
            if _out(now) < _out(was):
                gone = [e for e, arrows in _stuck(was).items() if arrows and e not in _stuck(now)]
                seen.add(
                    "an arrow back from a dead enemy" if gone else "an arrow back from a live enemy"
                )
    return seen


@pytest.mark.oracle
def test_the_reference_loader_rebuilds_the_fools_arrows_and_melody():
    from spire_bench.reference_loader import ReferenceLoader

    recording = _fool_fight("a", 60, "THE_KIN_BOSS")
    missing = {
        "a second slot",
        "two arrows in one enemy",
        "a shot that stuck",
        "an arrow back from a live enemy",
        "an arrow back from a dead enemy",
        "two melody plays in a turn",
        "a card of several notes",
    } - _covered(recording)
    assert not missing, f"the fight no longer passes through {sorted(missing)}: pick another seed"

    loader = ReferenceLoader()
    try:
        report = cf.check(
            loader, recording, schema=cf.load_schema(sts2_client.GAME_VERSION), resample_every=6
        )
    finally:
        loader.close()
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}, summary
    assert report.loaded >= 40 and report.stepped >= 20, summary
    notes = [
        line for lines in loader.reports for line in lines if "arrows" in line or "melody" in line
    ]
    assert notes == [], "the loader could not place an arrow or a melody play"


@pytest.mark.oracle
def test_arrows_load_as_shown_and_a_slot_no_enemy_can_hold_is_reported():
    """An arrow can be out of the quiver and in no enemy (its enemy left the
    fight). A view that puts a quiver's arrow into an enemy is not loaded as
    said, and the load report names it."""
    from spire_bench.reference_loader import ReferenceLoader

    observation = copy.deepcopy(_fool_fight("a", 1, "THE_KIN_BOSS")[0].observation)
    observation["arrows"] = [
        {"index": 0, "status": "Away"},
        {"index": 1, "status": "Retrieved"},
        {"index": 2, "status": "Away"},
    ]
    enemy = observation["enemies"][0]
    enemy["arrows"] = [2]
    enemy["powers"] = [
        *(enemy.get("powers") or []),
        {
            "id": "IMPALED_POWER",
            "name": "Impaled",
            "amount": 1,
            "display_amount": 2,
            "vars": {"HitCounter": 2, "Applier": 0},
        },
    ]
    loader = ReferenceLoader()
    try:
        state, _ = loader.load(observation, 1, None)
        view = loader.project(state)
        assert view["arrows"] == observation["arrows"]
        assert [e.get("arrows") for e in view["enemies"]] == [[2], None, None][
            : len(view["enemies"])
        ]
        impaled = [p for p in view["enemies"][0]["powers"] if p["id"] == "IMPALED_POWER"]
        assert [p["display_amount"] for p in impaled] == [2]
        assert not [line for line in state.report if "arrows" in line], state.report

        enemy["arrows"] = [2, 1, 7]
        state, _ = loader.load(observation, 1, None)
        assert loader.project(state)["enemies"][0]["arrows"] == [2]
        told = [line for line in state.report if line.startswith("arrows:")]
        assert len(told) == 2 and "slot 1, which is Retrieved" in told[0] and "slot 7" in told[1], (
            told
        )
    finally:
        loader.close()


@pytest.mark.oracle
def test_the_referees_own_observation_shows_the_arrows():
    """The fights above are played on a keyed host and projected. This one
    is the referee's own episode, as an agent gets it."""
    import referee_spike
    from spire_bench.replay_loader import record_episode

    rnd = random.Random(3)
    start = {
        "cmd": "start_run",
        "character": "Fool",
        "seed": "FOOLX",
        "ascension": 0,
        "act1": "roll",
        "rng_key": "0a" * 32,
    }

    def policy(obs: dict[str, Any]) -> dict[str, Any] | None:
        if obs.get("decision") == "combat_play" and _out(obs):
            return None  # an arrow is out: that is the observation to look at
        cmd = referee_spike.choose_legal(obs, rnd)
        return None if cmd is None else {"action": cmd["action"], "args": cmd.get("args") or {}}

    recording = record_episode(start, policy, max_decisions=80)
    fights = [s.observation for s in recording if s.observation.get("decision") == "combat_play"]
    assert fights and all(o.get("arrows") for o in fights), "a fight decision shows no slot"
    assert fights[0]["arrows"] == [{"index": 0, "status": "Retrieved"}]
    last = fights[-1]
    assert last["arrows"] == [{"index": 0, "status": "Away"}], "no arrow was shot: pick a seed"
    assert [arrows for arrows in _stuck(last).values() if arrows] == [[0]]


@pytest.mark.oracle
def test_a_plain_hosts_payload_does_not_carry_the_views_fool_fields(game):
    """The default payload feeds the parity fixtures and the PPO encoder, so
    what the view added is in the keyed and the referee's payload only."""
    game.start(seed="PLAIN", character="Fool")
    reply = game.send({"cmd": "set_player", "deck": ["QUICK_SHOT"] * 5 + ["WAH_CHO"] * 5})
    assert reply.get("type") != "error", reply
    state = game.send({"cmd": "enter_room", "type": "combat", "encounter": "THE_KIN_BOSS"})
    for _ in range(3):
        card = next(c for c in state["hand"] if c.get("can_play"))
        args = {"card_index": card["index"], "target_index": 0}
        state = game.send({"cmd": "action", "action": "play_card", "args": args})
    impaled = [p for e in state["enemies"] for p in e.get("powers") or []]
    assert any(p["id"] == "IMPALED_POWER" for p in impaled), "no arrow was shot"
    assert "arrows" not in state
    assert not [e for e in state["enemies"] if "arrows" in e]
    assert "melody_plays_this_turn" not in state["player"]
