"""Rigged fights for the reference loader's tests.

Random play from a starter deck that dies in act 1 never meets most of what
the loader has to rebuild. These fights are played with a chosen deck against
a chosen encounter on a keyed host, recorded through the view, and given to
the conformance suite like any other recording.
"""

from __future__ import annotations

import json
import random

from spire_bench import conformance as cf


def rigged_fight(
    character: str,
    deck: list[str],
    seed: str,
    decisions: int,
    encounter: str,
    relics: list[str] | None = None,
) -> list[cf.Step]:
    """A fight of ``character`` with ``deck`` against ``encounter``: random
    legal plays drawn from ``seed``, at most ``decisions`` of them. The deck
    must hold no card that opens a choice, which would end the recording.
    ``relics`` is the whole list the player then owns, the starter relic
    included if it is to stay."""
    from spire_bench.reference_loader import start_host
    from spire_bench.replay_loader import Host

    rnd = random.Random(seed)
    game, projector = start_host(character, 0), Host("referee")
    try:
        player = {"hp": 900, "max_hp": 900, "deck": deck}
        if relics is not None:
            player["relics"] = relics
        reply = game.send({"cmd": "set_player", **player})
        assert reply.get("type") != "error", reply
        payload = game.send({"cmd": "enter_room", "type": "combat", "encounter": encounter})
        steps: list[cf.Step] = []
        while payload.get("decision") == "combat_play":
            view = json.loads(
                projector.send({"cmd": "referee_project", "payload": payload})["view"]
            )
            if len(steps) == decisions:
                steps.append(cf.Step(view, None))
                break
            legal = next(
                v for v in game.send({"cmd": "legal_actions"}).values() if isinstance(v, list)
            )
            plays = [a for a in legal if a["action"] == "play_card"]
            pick = rnd.choice(plays) if plays and rnd.random() < 0.93 else {"action": "end_turn"}
            args = {k: v for k, v in pick.items() if k != "action" and v is not None}
            steps.append(cf.Step(view, {"action": pick["action"], "args": args}))
            payload = game.send({"cmd": "action", "action": pick["action"], "args": args})
        return steps
    finally:
        game.close()
        projector.close()
