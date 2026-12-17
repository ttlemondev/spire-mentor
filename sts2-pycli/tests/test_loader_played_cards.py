"""The reference loader on the cards that ask which card was played
(GH #2176).

Fetch draws a card unless this Fetch was already played this turn. Bolas,
Thrumming Hatchet and (from v0.113.0) Bounce come back to the hand at the start of the turn
after one they were played in, and History Course then plays a copy of that
turn's last Attack. The view marks the pile cards that were played this turn
(``played_this_turn``) and the last Attack among them
(``last_attack_played_this_turn``), and a loaded fight has to answer each
card from the marks.

All but a second play of a Fetch resolve on a step that draws cards. The
suite reports such a step apart and its one-step check cannot fail on it, so
these tests read what it reports there: the piles' sizes, the enemy's HP and
the count of the fight's plays, none of which a draw order changes.
"""

from __future__ import annotations

import copy
import re

import pytest
import sts2_client
from loader_fights import rigged_fight
from spire_bench import conformance as cf

pytestmark = pytest.mark.skipif(
    sts2_client.GAME_VERSION < "v0.111.0", reason="the reference loader is built from v0.111.0"
)

MARKS = ("played_this_turn", "last_attack_played_this_turn")
PILES = ("hand", "draw_pile", "discard_pile", "exhaust_pile", "play_pile")

#: Per fight: the character, the deck (no card opens a choice), the
#: encounter, the relics, the decisions to record (enough to cover the fight
#: on the three builds), and what the suite reports on the steps that draw
#: once the marks are taken away. History Course plays its copy at no chosen
#: target, so its fight has one enemy: the copy's hit then shows in that
#: enemy's HP whatever the RNG picks.
FIGHTS: dict[str, tuple[str, list[str], str, list[str] | None, int, str]] = {
    "fetch": (
        "NECROBINDER",
        [*["FETCH"] * 6, *["STRIKE_NECROBINDER"] * 2, *["DEFEND_NECROBINDER"] * 2],
        "THE_KIN_BOSS",
        None,
        14,
        "hand (size)",
    ),
    "bolas": (
        "IRONCLAD",
        [
            *["BOLAS"] * 3,
            *["THRUMMING_HATCHET"] * 3,
            *["STRIKE_IRONCLAD"] * 4,
            *["DEFEND_IRONCLAD"] * 4,
        ],
        "THE_KIN_BOSS",
        None,
        12,
        "hand (size)",
    ),
    "history_course": (
        "IRONCLAD",
        [*["STRIKE_IRONCLAD"] * 5, *["DEFEND_IRONCLAD"] * 5, *["BASH"] * 2],
        "VANTOM_BOSS",
        ["BURNING_BLOOD", "HISTORY_COURSE"],
        8,
        "enemies[].hp",
    ),
}
if sts2_client.GAME_VERSION >= "v0.113.0":
    # Bounce is the Fool's. The melody cards beside it are plays the loader
    # writes by their notes, in the order the view lists them.
    FIGHTS["bounce"] = (
        "FOOL",
        [
            *["BOUNCE"] * 4,
            *["KI_HOP"] * 3,
            *["WAH_SWEEP"] * 3,
            *["CHO_FIRM"] * 2,
            *["WAH_CHO"] * 2,
        ],
        "THE_KIN_BOSS",
        None,
        11,
        "hand (size)",
    )


def _fight(name: str) -> list[cf.Step]:
    character, deck, encounter, relics, decisions, _ = FIGHTS[name]
    return rigged_fight(character, deck, "a", decisions, encounter, relics)


def _cards(observation: dict) -> list[dict]:
    return [card for pile in PILES for card in observation.get(pile) or []]


def _covered(name: str, recording: list[cf.Step]) -> list[str]:
    """What of the fight's point the recording never reached."""
    seen = set()
    for step in recording:
        observation, action = step.observation, step.action
        if not action:
            continue
        if action["action"] == "play_card":
            card = observation["hand"][action["args"]["card_index"]]
            if card.get("played_this_turn"):
                seen.add("played again " + card["id"])
        elif action["action"] == "end_turn":
            for card in _cards(observation):
                if card.get("played_this_turn"):
                    seen.add("ended the turn after " + card["id"])
                if card.get("last_attack_played_this_turn"):
                    seen.add("ended the turn with a last Attack")
    need = {
        "fetch": ["played again CARD.FETCH"],
        "bolas": [
            "ended the turn after CARD.BOLAS",
            "ended the turn after CARD.THRUMMING_HATCHET",
        ],
        "history_course": ["ended the turn with a last Attack"],
        "bounce": ["ended the turn after CARD.BOUNCE"],
    }[name]
    return [point for point in need if point not in seen]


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


def _reported_apart(report: cf.Report) -> set[str]:
    """The fields that differed on the steps that used sampled hidden state."""
    return {re.sub(r"\[\d+\]", "[]", d.path) for d in report.random_differences}


@pytest.mark.oracle
@pytest.mark.parametrize("name", list(FIGHTS))
def test_a_loaded_fight_knows_which_cards_were_played_this_turn(name: str):
    """With the marks the loaded fight steps as the game did, on the steps
    that draw too. Without them it does not: a played Fetch draws again, a
    played Bolas or Thrumming Hatchet stays in the discard pile, History
    Course plays nothing."""
    recording = _fight(name)
    missing = _covered(name, recording)
    assert not missing, f"the recording never {missing}: record more decisions"
    without = copy.deepcopy(recording)
    for step in without:
        for card in _cards(step.observation):
            for mark in MARKS:
                card.pop(mark, None)
    differs = FIGHTS[name][5]

    report, notes = _check(recording)
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}, summary
    assert report.loaded == len(recording) and report.stepped >= 2, summary
    assert differs not in _reported_apart(report), summary
    assert not [path for path in _reported_apart(report) if path.endswith("(size)")], summary
    assert not [line for line in notes if line.startswith("history:")], notes

    report, _ = _check(without)
    assert differs in _reported_apart(report), report.summary()


#: A Fool deck small enough to be drawn through within a turn (Ki Hop,
#: Finesse and Flash of Steel draw), so a card is played twice in one. Ki Hop
#: and Ki Rest share a note and differ in type.
MELODY_DECK = [
    *["KI_HOP"] * 3,
    *["KI_REST"] * 2,
    *["WAH_CHO"] * 2,
    *["WAH_TOUCH"] * 2,
    *["FINESSE"] * 2,
    *["FLASH_OF_STEEL"] * 2,
]
MELODY_NOTES = {
    "CARD.KI_HOP": "Ki",
    "CARD.KI_REST": "Ki",
    "CARD.WAH_CHO": "WahCho",
    "CARD.WAH_TOUCH": "Wah",
}


def _melody_cases(observation: dict) -> set[str]:
    """Which of the two cases the loader has to tell apart a decision shows."""
    melody = observation["player"].get("melody_plays_this_turn") or []
    marked = [card for card in _cards(observation) if card.get("played_this_turn")]
    seen = set()
    types: dict[str, set[str]] = {}
    for card in marked:
        if notes := MELODY_NOTES.get(card["id"]):
            types.setdefault(notes, set()).add(card["type"])
    if any(len(of_notes) > 1 for of_notes in types.values()):
        seen.add("an Attack and a Skill of one note, both played")
    last = next((card for card in marked if card.get("last_attack_played_this_turn")), None)
    notes = MELODY_NOTES.get(last["id"]) if last else None
    if notes and melody.count(notes) > 1:
        later = melody[melody.index(notes) + 1 :]
        if any(
            card is not last and card["type"] == "Attack" and MELODY_NOTES.get(card["id"]) in later
            for card in marked
        ):
            seen.add("the last Attack played twice, another melody Attack between")
    return seen


@pytest.mark.oracle
@pytest.mark.skipif(
    sts2_client.GAME_VERSION < "v0.113.0", reason="the Fool is in the game from v0.113.0"
)
def test_a_marked_melody_card_takes_a_melody_play_of_its_notes_and_type():
    """The view lists the turn's melody plays by their notes, and counts the
    turn's plays by type. A marked card with notes is one of those melody
    plays: of its own type where a Skill has the same notes, and the last one
    of its notes where it is the turn's last Attack and was played twice."""
    recording = rigged_fight("FOOL", MELODY_DECK, "a", 16, "THE_KIN_BOSS")
    seen = set().union(*(_melody_cases(step.observation) for step in recording))
    missing = {
        "an Attack and a Skill of one note, both played",
        "the last Attack played twice, another melody Attack between",
    } - seen
    assert not missing, f"the fight no longer passes through {sorted(missing)}: pick another seed"

    report, notes = _check(recording)
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}, summary
    assert report.loaded == len(recording), summary
    assert not [line for line in notes if line.startswith("history:")], notes


@pytest.mark.oracle
def test_a_mark_the_turns_plays_do_not_cover_is_reported():
    """The view counts the turn's plays by type. A marked card that count
    has no play for is not written into the fight's history: the load says
    so."""
    from spire_bench.reference_loader import ReferenceLoader

    observation = copy.deepcopy(_fight("bolas")[0].observation)
    assert not sum(observation["player"].get("cards_played_this_turn") or [])
    observation["hand"][0]["played_this_turn"] = True
    loader = ReferenceLoader()
    try:
        loader.load(observation, 1, None)
        notes = [line for line in loader.reports[-1] if line.startswith("history:")]
    finally:
        loader.close()
    assert len(notes) == 1 and "is marked as played this turn" in notes[0], notes
