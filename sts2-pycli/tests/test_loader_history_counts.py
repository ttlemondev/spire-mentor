"""The reference loader on the cards that read the fight's history
(GH #2176).

Rattle hits once more for each time Osty attacked this turn, Radiate once
for each star gained, Helix Drill once for each energy spent. Death's Door
repeats its Block if Doom was applied this turn, Voltaic channels a
Lightning for each one channeled this fight, and Void Form gives free plays
until its count of the turn's cards is full. A loaded fight has to answer
each as the game does, from the counts the view shows.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
import sts2_client
from loader_fights import rigged_fight
from spire_bench import conformance as cf

pytestmark = pytest.mark.skipif(
    sts2_client.GAME_VERSION < "v0.111.0", reason="the reference loader is built from v0.111.0"
)

COUNTS = (
    "osty_attacks_this_turn",
    "stars_gained_this_turn",
    "doom_applied_this_turn",
    "lightning_channeled_this_combat",
    "energy_spent_this_turn",
)
TURN_COUNTS = ("CardsPlayedThisTurn", "InfiniteAutoPlaysThisTurn")
CARD_MARKS = ("played_this_turn", "last_attack_played_this_turn")
PILES = ("hand", "draw_pile", "discard_pile", "exhaust_pile", "play_pile")

#: Per character: a deck of the readers and of the cards that feed their
#: counts (none opens a choice), the seed, the decisions to record (enough
#: for every reader on the three builds) and each reader with its count.
#: Flatten is in the deck for Osty's attacks and not among the readers: a
#: Flatten in a pile has its cost on the card, and only one that is created
#: after Osty attacked reads the history. No card here creates one.
FIGHTS: dict[str, tuple[list[str], str, int, dict[str, str]]] = {
    "NECROBINDER": (
        [
            *["FLATTEN"] * 3,
            *["RATTLE"] * 3,
            *["DEATHS_DOOR"] * 3,
            *["POKE"] * 4,
            *["UNLEASH"] * 2,
            *["BLIGHT_STRIKE"] * 3,
            *["NEGATIVE_PULSE"] * 2,
            *["STRIKE_NECROBINDER"] * 2,
            *["DEFEND_NECROBINDER"] * 2,
        ],
        "d",
        46,
        {
            "RATTLE": "osty_attacks_this_turn",
            "DEATHS_DOOR": "doom_applied_this_turn",
        },
    ),
    "REGENT": (
        [
            *["RADIATE"] * 4,
            *["GLOW"] * 3,
            *["GATHER_LIGHT"] * 3,
            *["SOLAR_STRIKE"] * 3,
            *["SHINING_STRIKE"] * 3,
            *["VENERATE"] * 2,
            *["VOID_FORM"] * 4,
            *["STRIKE_REGENT"] * 2,
            *["DEFEND_REGENT"] * 2,
        ],
        "d",
        30,
        {"RADIATE": "stars_gained_this_turn"},
    ),
    "DEFECT": (
        [
            *["VOLTAIC"] * 3,
            *["HELIX_DRILL"] * 4,
            *["ZAP"] * 4,
            *["BALL_LIGHTNING"] * 4,
            *["STRIKE_DEFECT"] * 3,
            *["DEFEND_DEFECT"] * 2,
        ],
        "b",
        28,
        {
            "VOLTAIC": "lightning_channeled_this_combat",
            "HELIX_DRILL": "energy_spent_this_turn",
        },
    ),
}


#: A build whose fight needs another seed. v0.115.0's Blight Strike deals 9
#: (8 before), so a Kin Follower dies a play earlier, the random walk of
#: seed "d" parts from decision 35 and never plays Death's Door after Doom.
#: Seed "c" shows no Doom at a Death's Door play on v0.111.0.
_SEED_BY_BUILD = {("NECROBINDER", "v0.115.0"): "c"}


def _fight(character: str) -> list[cf.Step]:
    deck, seed, decisions, _ = FIGHTS[character]
    seed = _SEED_BY_BUILD.get((character, sts2_client.GAME_VERSION), seed)
    return rigged_fight(character, deck, seed, decisions, "THE_KIN_BOSS")


def _played_with_its_count(recording: list[cf.Step], card: str, count: str) -> bool:
    """Whether ``card`` was played at a decision that showed ``count``."""
    for step in recording:
        action = step.action
        if (
            not action
            or action["action"] != "play_card"
            or not step.observation["player"].get(count)
        ):
            continue
        if step.observation["hand"][action["args"]["card_index"]]["id"].endswith(card):
            return True
    return False


def _turn_count(observation: dict[str, Any], power: str, name: str) -> int | None:
    for shown in observation.get("player_powers") or []:
        if shown["id"] == power:
            return (shown.get("vars") or {}).get(name)
    return None


def _check(recording: list[cf.Step]) -> tuple[cf.Report, list[str]]:
    from spire_bench.reference_loader import ReferenceLoader

    loader = ReferenceLoader()
    try:
        report = cf.check(
            loader, recording, schema=cf.load_schema(sts2_client.GAME_VERSION), resample_every=6
        )
    finally:
        loader.close()
    return report, [line for lines in loader.reports for line in lines]


@pytest.mark.oracle
@pytest.mark.parametrize("character", list(FIGHTS))
def test_a_loaded_fight_answers_the_cards_that_read_its_history(character: str):
    """Death's Door, Radiate and Helix Drill are held by the one-step check
    (the test below shows it failing without the counts). A play of Rattle
    or Voltaic moves the RNG, so the suite reports that step apart and the
    one-step check cannot fail on it: what holds those two is that their
    count loads back as shown (the round trip)."""
    recording = _fight(character)
    readers = FIGHTS[character][3]
    missing = [
        card
        for card, count in readers.items()
        if not _played_with_its_count(recording, card, count)
    ]
    assert not missing, f"{missing} never played with its count shown: pick another seed"
    if character == "REGENT":
        counted = [
            _turn_count(s.observation, "VOID_FORM_POWER", "CardsPlayedThisTurn") for s in recording
        ]
        assert any(counted), "Void Form never counted a card: pick another seed"

    report, notes = _check(recording)
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}, summary
    assert report.loaded == len(recording) and report.stepped >= 5, summary
    assert not [line for line in notes if line.startswith("history:")], notes


@pytest.mark.oracle
def test_the_same_fight_steps_differently_without_its_counts():
    """The check above can fail: without the stars gained, Radiate hits too
    few times and the enemies keep HP they lost in the recording."""
    recording = _fight("REGENT")
    for step in recording:
        for count in COUNTS:
            step.observation["player"].pop(count, None)
        for shown in step.observation.get("player_powers") or []:
            for name in TURN_COUNTS:
                (shown.get("vars") or {}).pop(name, None)
    report, _ = _check(recording)
    assert not report.passed["one_step"]
    stepped = {d.path.rsplit(".", 1)[-1] for d in report.desyncs}
    assert "hp" in stepped, sorted(stepped)


@pytest.mark.oracle
def test_hellraisers_count_of_the_turn_loads_as_shown():
    """Hellraiser counts its auto-plays only while every enemy has infinite
    HP, and stops at nine. No fight here has such an enemy, so the count is
    set by hand and has to come back."""
    from spire_bench.reference_loader import ReferenceLoader

    deck = [*["HELLRAISER"] * 6, *["DEFEND_IRONCLAD"] * 6]
    recording = rigged_fight("IRONCLAD", deck, "a", 30, "THE_KIN_BOSS")
    name = "InfiniteAutoPlaysThisTurn"
    observation = copy.deepcopy(
        next(
            step.observation
            for step in recording
            if _turn_count(step.observation, "HELLRAISER_POWER", name) is not None
        )
    )
    assert _turn_count(observation, "HELLRAISER_POWER", name) == 0
    for shown in observation["player_powers"]:
        if shown["id"] == "HELLRAISER_POWER":
            shown["vars"][name] = 7
    loader = ReferenceLoader()
    try:
        state, _ = loader.load(observation, 1, None)
        assert _turn_count(loader.project(state), "HELLRAISER_POWER", name) == 7
    finally:
        loader.close()


@pytest.mark.oracle
def test_a_plain_hosts_payload_does_not_carry_the_views_counts(game):
    """The default payload feeds the parity fixtures and the PPO encoder, so
    what the view added is in the keyed and the referee's payload only."""
    game.start(seed="PLAIN", character="Regent")
    deck = [*["VOID_FORM"] * 2, *["GLOW"] * 6, *["GATHER_LIGHT"] * 4]
    reply = game.send({"cmd": "set_player", "hp": 900, "max_hp": 900, "deck": deck})
    assert reply.get("type") != "error", reply
    state = game.send({"cmd": "enter_room", "type": "combat", "encounter": "THE_KIN_BOSS"})
    played_under_void_form = 0
    for _ in range(40):
        powers = state.get("player_powers") or []
        void_form = any(p["id"] == "VOID_FORM_POWER" for p in powers)
        assert not [count for count in COUNTS if count in state["player"]]
        assert not [n for p in powers for n in TURN_COUNTS if n in (p.get("vars") or {})]
        # Nor the marks on the cards played this turn (view 0.6).
        cards = [c for pile in PILES for c in state.get(pile) or []]
        assert not [m for c in cards for m in CARD_MARKS if m in c]
        playable = [c for c in state["hand"] if c.get("can_play")]
        if not playable:
            state = game.send({"cmd": "action", "action": "end_turn", "args": {}})
            continue
        # Void Form first, so that the plays after it are the ones it counts.
        card = next((c for c in playable if c["id"].endswith("VOID_FORM")), playable[0])
        args = {"card_index": card["index"]}
        state = game.send({"cmd": "action", "action": "play_card", "args": args})
        played_under_void_form += void_form
    assert played_under_void_form >= 3, played_under_void_form


def test_a_card_whose_text_follows_the_fight_did_not_leave_the_draw_pile():
    """A counted card's text is live wherever the card lies: Helix Drill in
    the draw pile reads one hit more after each energy spent. The one-step
    check took that for a draw from the unknown part of the pile and set
    the step aside as random (v0.113.0: 5 of the Defect fight's 9 steps)."""
    from spire_bench.reference_loader import _used_the_sample

    drill = {"id": "CARD.HELIX_DRILL", "index": 0, "description": "Deal 3 damage. (Hits 0 times)"}
    zap = {"id": "CARD.ZAP", "index": 1, "description": "Channel 1 Lightning."}
    before = {"rng": {"shuffle": 1}, "draw_pile": [drill, zap], "draw_pile_top": []}
    spent = {**drill, "description": "Deal 3 damage. (Hits 1 times)"}
    assert not _used_the_sample(before, {**before, "draw_pile": [spent, zap]})
    # A card that left from below what the observation showed did use the sample.
    assert _used_the_sample(before, {**before, "draw_pile": [{**zap, "index": 0}]})
    assert _used_the_sample(before, {**before, "rng": {"shuffle": 2}})
