"""The map's quest icons in the referee view.

Fur Coat marks 8 fights of the act (enemies there start at 1 HP) with a roll
from the run's own seed, and the game draws a quest icon on each marked node
(``NNormalMapPoint._questIcon``). The host lists a node's quests, and the
referee view keeps them: a player sees which rooms are marked.
"""

from __future__ import annotations

from sts2_client import Game
from test_referee_rng import _project


def _quests(m: dict) -> list[tuple[int, int, str, list[str]]]:
    return [
        (n["col"], n["row"], n["type"], n["quests"])
        for row in m.get("rows") or []
        for n in row
        if n.get("quests")
    ]


#: Seeds tried for a Nonupeipe that offers Fur Coat. The event draws 3 of its
#: relics with the run's seed, and a build that changes the list changes the
#: draw (v0.113.0 filters it before the shuffle): `FURCOAT2` offers the coat
#: on v0.111.0 and not on v0.113.0, where 12 of these 30 do.
_SEEDS = [f"FURCOAT{n}" for n in range(1, 31)]


def _fur_coat_option(g: Game, seed: str) -> int | None:
    """Walk a new run to Nonupeipe; the index of its Fur Coat option, if it has one."""
    state = g.start(character="Ironclad", seed=seed)
    g.skip_neow(state)
    assert _quests(g.get_map()) == []
    v = g.enter_room("event", event="NONUPEIPE")
    keys = [str(o.get("text_key")) for o in v.get("options") or []]
    return next((i for i, k in enumerate(keys) if k.endswith(".FUR_COAT")), None)


def test_fur_coat_marks_show_on_the_map_and_survive_the_view(game):
    others: list[Game] = []
    try:
        for seed in _SEEDS:
            pick = _fur_coat_option(game, seed)
            if pick is not None:
                break
            game = Game()  # one run per process
            others.append(game)
        else:
            raise AssertionError(f"none of {_SEEDS[0]}..{_SEEDS[-1]} offers Fur Coat at Nonupeipe")
        r = game.choose_option(pick)
        assert r.get("type") != "error", r
        m = game.get_map()
    finally:
        for g in others:
            g.close()
    marked = _quests(m)
    assert len(marked) == 8, marked
    assert all(t in ("Monster", "Elite") and q == ["FUR_COAT"] for _, _, t, q in marked), marked

    # Every decision carries the map under "map".
    view = _project({"type": "decision", "decision": "map_select", "map": m})
    assert view["_unclassified"] == []
    assert _quests(view["map"]) == marked
