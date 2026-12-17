"""set_player rebuilds a card's saved properties (RunSimulator.cs SetSavedCardProps).

A deck entry {"id", "props"} sets the card's [SavedProperty] values before the
upgrade, as CardModel.FromSerializable does (CardModel.cs:2246-2267). Without
them a Mad Science is created with TinkerTimeType None, a dead card
(MadScience.cs:195-207), and The Scythe loses its growth (TheScythe.cs:94).
"""

from __future__ import annotations

import pytest
from sts2_client import Game


@pytest.fixture
def game():
    g = Game()
    g.skip_neow(g.start(character="Necrobinder", seed="PROPS1"))
    yield g
    g.close()


def _deck(reply):
    assert reply.get("type") == "ok", reply
    return {c["id"]: c for c in reply["player"]["deck"]}


def test_saved_properties_rebuild_mad_science_and_the_scythe(game):
    deck = _deck(
        game.set_player(
            deck=[
                {
                    "id": "MAD_SCIENCE+1",
                    "props": {"TinkerTimeType": "Skill", "TinkerTimeRider": "Wisdom"},
                },
                {"id": "THE_SCYTHE", "props": {"CurrentDamage": 23, "IncreasedDamage": 10}},
                {"id": "GENETIC_ALGORITHM", "props": {"CurrentBlock": 7, "IncreasedBlock": 6}},
            ],
            relics=[],
            potions=[],
        )
    )
    ms = deck["CARD.MAD_SCIENCE"]
    assert (ms["type"], ms["tinker_time_rider"], ms["upgraded"]) == ("Skill", "Wisdom", True)
    assert deck["CARD.THE_SCYTHE"]["stats"]["damage"] == 23
    assert deck["CARD.GENETIC_ALGORITHM"]["stats"]["block"] == 7


def test_a_bare_mad_science_is_the_unconfigured_card(game):
    # The transplant artifact the props exist for: type None, no rider.
    deck = _deck(game.set_player(deck=["MAD_SCIENCE"], relics=[], potions=[]))
    assert deck["CARD.MAD_SCIENCE"]["type"] == "None"


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"id": "THE_SCYTHE", "props": {"Bogus": 1}}, "TheScythe has no saved property Bogus"),
        ({"id": "MAD_SCIENCE", "props": {"TinkerTimeType": "Spell"}}, "bad TinkerTimeType 'Spell'"),
        ({"id": "THE_SCYTHE", "props": {"CurrentDamage": "x"}}, "bad CurrentDamage"),
    ],
)
def test_a_property_the_card_cannot_take_is_refused(game, entry, message):
    reply = game.set_player(deck=[entry])
    assert reply.get("type") == "error"
    assert message in reply["message"]
