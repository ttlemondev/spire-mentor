"""GH #2125: a card pick the dropped mirror could not take is answered off a
scratch fight seeded from the world's board, not with index 0."""

from __future__ import annotations

from typing import Any

import sts2_rs
from combat_mirror import CombatMirror, MirrorPolicy
from headless_eval import _locate_options, _scratch_choice_picks
from sts2_hint.recommender import RecommendConfig


def _card(cid: str, upgraded: bool = False) -> dict[str, Any]:
    return {"id": cid, "upgraded": upgraded}


def test_locate_options_prefers_the_pile_the_kind_names():
    fight = {
        "deck": {
            "hand": [_card("DEFEND_REGENT"), _card("VOLLEY")],
            "draw_pile": [_card("VOLLEY"), _card("DEFEND_REGENT", True), _card("DEFEND_REGENT")],
        }
    }
    opts = [_card("DEFEND_REGENT"), _card("DEFEND_REGENT", True), _card("VOLLEY")]
    got = _locate_options(fight, "add_from_draw_by_type", opts)
    assert got is not None
    assert [(o["pile"], o["index"]) for o in got] == [("draw", 2), ("draw", 1), ("draw", 0)]
    in_hand = _locate_options(fight, "transform_in_hand_to_minion_sacrifice", opts[:1])
    assert in_hand is not None
    assert (in_hand[0]["pile"], in_hand[0]["index"]) == ("hand", 0)


def test_locate_options_claims_each_card_once_and_refuses_a_missing_one():
    fight = {"deck": {"hand": [_card("STRIKE_IRONCLAD"), _card("STRIKE_IRONCLAD")]}}
    got = _locate_options(fight, "exhaust_from_hand", [_card("STRIKE_IRONCLAD")] * 2)
    assert got is not None
    assert [o["index"] for o in got] == [0, 1]
    assert _locate_options(fight, "exhaust_from_hand", [_card("STRIKE_IRONCLAD")] * 3) is None


def test_the_student_picks_on_the_scratch_fight(tmp_path):
    """Armaments' upgrade_in_hand over four identical cards, with no parked
    choice anywhere: the scratch locates them in the world's hand and the
    student's pick comes back instead of the minimum selection."""
    world = sts2_rs.build_scenario_state(
        3, "Ironclad", ["ARMAMENTS"] * 10, 80, 80, [], "SHRINKER_BEETLE_WEAK"
    )
    wire = sts2_rs.state_to_dict(world)
    assert world.apply_step({"action": "play", "card_index": 0}) == "pending_choice"
    pc = world.pending_choice()
    assert pc is not None
    options = [{"id": c["id"], "upgraded": c["upgraded"]} for c in pc["cards"]]
    # The world's board at the screen: the played card has left the hand.
    board = sts2_rs.state_to_dict(world)
    board.pop("pending_choice", None)

    seen: list[Any] = []

    def student(cs: Any, max_select: int) -> list[int]:
        seen.append(sts2_rs.state_to_dict(cs))
        return [2]

    dropped = CombatMirror(
        RecommendConfig(character="Ironclad"),
        policy=MirrorPolicy.OBSERVE,
        log_path=tmp_path / "div.jsonl",
    )
    picks = _scratch_choice_picks(
        board,
        pc["kind"],
        options,
        (pc["min_select"], pc["max_select"], pc["can_skip"]),
        {},
        dropped,
        RecommendConfig(character="Ironclad", sims=8),
        student,
    )
    assert picks == [2]
    assert seen, "the student was asked"
    assert not dropped.alive, "the real mirror stays dropped"
    assert wire["deck"]["hand"], "fixture sanity"
