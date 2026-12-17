"""A counted card's text shows the live count, as the game draws it.

NCard fills each dynamic var's shown value before it draws the card
(CardModel.UpdateDynamicVarPreview); the host rendered the bare description,
so Pull From Below read "(Hits 0 times)" with Ethereal plays behind it
(PullFromBelow.cs: CalculatedHits counts CardPlayFinishedEntry.WasEthereal).

From v0.113.0 a hit count is a type of its own, and the game shows it after
ModifyAttackHitCount for a card in hand (HitCountVar.GetPreviewValue):
Thumbscrew adds a hit to a multi-hit Attack, and the card says so.
"""

from __future__ import annotations

import re

import pytest
import sts2_client

_HIT_COUNT_VARS = tuple(int(p) for p in sts2_client.GAME_VERSION.lstrip("v").split(".")) >= (
    0,
    113,
    0,
)


def _hits(state: dict) -> list[int]:
    hand = state["hand"]
    return [
        int(re.search(r"\(Hits (\d+) times?\)", c["description"]).group(1))
        for c in hand
        if c["id"].endswith("PULL_FROM_BELOW")
    ]


def test_pull_from_below_shows_the_ethereal_plays(game):
    state = game.start(character="Necrobinder", seed="CALCTEXT1")
    game.skip_neow(state)
    deck = ["PULL_FROM_BELOW"] * 2 + ["APPARITION"] * 3
    r = game.set_player(hp=70, max_hp=80, deck=deck, relics=[], potions=[])
    assert r.get("type") != "error", r
    s = game.enter_room("combat", encounter="TOADPOLES_WEAK")
    assert _hits(s) == [0, 0], [c["description"] for c in s["hand"]]
    app = next(i for i, c in enumerate(s["hand"]) if c["id"].endswith("APPARITION"))
    s = game.play_card(app)
    assert s.get("type") != "error", s
    assert _hits(s) == [1, 1], [c["description"] for c in s["hand"]]


@pytest.mark.skipif(
    not _HIT_COUNT_VARS, reason="Thumbscrew and the hit-count vars exist from v0.113.0"
)
def test_thumbscrew_adds_its_hit_to_the_text_of_a_card_in_hand(game):
    state = game.start(character="Necrobinder", seed="CALCTEXT2")
    game.skip_neow(state)
    deck = ["PULL_FROM_BELOW", "PECK"] + ["APPARITION"] * 3
    r = game.set_player(hp=70, max_hp=80, deck=deck, relics=["THUMBSCREW"], potions=[])
    assert r.get("type") != "error", r
    s = game.enter_room("combat", encounter="TOADPOLES_WEAK")
    peck = next(c["description"] for c in s["hand"] if c["id"].endswith("PECK"))
    assert "4 times" in peck, peck  # a fixed count of 3, and Thumbscrew's one
    for hits in (1, 3):  # one hit is no multi-hit attack; two are, and get a third
        app = next(i for i, c in enumerate(s["hand"]) if c["id"].endswith("APPARITION"))
        s = game.play_card(app)
        assert s.get("type") != "error", s
        assert _hits(s) == [hits], [c["description"] for c in s["hand"]]
