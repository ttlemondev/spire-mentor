"""The loader conformance suite (``spire-bench/LOADER.md``) and the
hidden-state manifest (``spire-bench/hidden-state.json``).

The suite has to tell a good loader from a bad one, so each check is shown
both passing and failing: on toy loaders without a game, and on the control
loader that replays the referee's own episode on a keyed host.
"""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest
import sts2_client
from spire_bench import conformance as cf
from spire_bench.conformance import Step, Stepped

GATED_BUILDS = ("v0.111.0", "v0.113.0", "v0.114.0", "v0.115.0")


# ── the manifest ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("build", GATED_BUILDS)
def test_the_manifest_accounts_for_everything_the_view_hides(build: str):
    assert cf.manifest_problems(cf.load_manifest(), cf.load_schema(build)) == []


def test_a_hidden_path_without_a_manifest_entry_is_a_problem():
    manifest, schema = cf.load_manifest(), cf.load_schema("v0.111.0")
    schema["hidden"].append("enemies[].secret_plan")
    manifest["hidden"][0]["constrained_by"].append("no_such_field")
    problems = cf.manifest_problems(manifest, schema)
    assert "the view hides enemies[].secret_plan, the manifest does not say why" in problems
    assert "rng: no_such_field is not in the view" in problems


def test_the_prose_manifest_names_every_entry_and_path():
    prose = (cf.SPIRE_BENCH / "hidden-state.md").read_text(encoding="utf-8")
    manifest = cf.load_manifest()
    for entry in manifest["hidden"]:
        assert f"`{entry['id']}`" in prose, entry["id"]
        for path in entry["withheld"]:
            assert f"`{path}`" in prose, path


# ── the checks, on toy loaders (no game) ────────────────────────────────────


def _combat(hand: list[str], draw: list[str], energy: int, hp: int) -> dict[str, Any]:
    def card(cid: str, i: int) -> dict[str, Any]:
        return {"id": cid, "name": cid.title(), "type": "Attack", "cost": 1, "index": i}

    return {
        "type": "decision",
        "decision": "combat_play",
        "context": {"floor": 3},
        "encounter_id": "TOY",
        "round": 1,
        "energy": energy,
        "max_energy": 3,
        "hand": [card(c, i) for i, c in enumerate(hand)],
        "draw_pile": [card(c, i) for i, c in enumerate(sorted(draw))],
        "draw_pile_count": len(draw),
        "discard_pile": [],
        "enemies": [{"id": "RAT", "name": "Rat", "hp": hp, "max_hp": 20, "block": 0}],
        "player": {"hp": 50, "max_hp": 70, "block": 0, "gold": 99},
    }


def _toy_recording() -> list[Step]:
    """A fight of three decisions and the reward after it."""
    play = {"action": "play_card", "args": {"card_index": 0}}
    return [
        Step(_combat(["A", "B"], ["C", "D", "E"], energy=3, hp=20), play),
        Step(_combat(["B"], ["C", "D", "E"], energy=2, hp=14), play),
        Step(_combat([], ["C", "D", "E"], energy=1, hp=8), {"action": "end_turn", "args": {}}),
        Step({"type": "decision", "decision": "rewards", "context": {"floor": 3}, "rewards": []}),
    ]


class ToyLoader:
    """A loader for the toy fight: the state is the observation plus a draw
    order from the fill seed. A played card costs 1 energy and deals 6."""

    omits: tuple[str, ...] = ()

    def supports(self, observation: dict[str, Any]) -> bool:
        return observation["decision"] == "combat_play"

    def watch(self, observation: dict[str, Any], carry: Any) -> Any:
        return carry

    def load(self, observation: dict[str, Any], fill_seed: int, carry: Any) -> tuple[Any, Any]:
        view = copy.deepcopy(observation)
        order = [c["id"] for c in view["draw_pile"]]
        random.Random(fill_seed).shuffle(order)
        return {"view": view, "order": order}, carry

    def project(self, state: Any) -> dict[str, Any]:
        return state["view"]

    def hidden(self, state: Any) -> str:
        return ",".join(state["order"])

    def step(self, state: Any, action: dict[str, Any]) -> Stepped | None:
        if action["action"] != "play_card":
            return None
        view = state["view"]
        view["hand"].pop(action["args"]["card_index"])
        for i, card in enumerate(view["hand"]):
            card["index"] = i
        view["energy"] -= 1
        view["enemies"][0]["hp"] -= 6
        return Stepped(view)


def _check(loader: Any) -> cf.Report:
    return cf.check(loader, _toy_recording(), schema=cf.load_schema("v0.111.0"))


def test_a_loader_that_rebuilds_the_fight_passes_all_three_checks():
    report = _check(ToyLoader())
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}
    assert (report.decisions, report.loaded, report.stepped) == (4, 3, 2)
    # The step out of the fight is not compared: a new screen's content is hidden.
    assert report.screen_changes == 1 and report.cannot_step == 0


def test_a_loader_that_changes_a_public_field_fails_the_round_trip():
    class Wrong(ToyLoader):
        def project(self, state: Any) -> dict[str, Any]:
            view = copy.deepcopy(state["view"])
            view["enemies"][0]["hp"] += 1
            return view

    report = _check(Wrong())
    assert not report.passed["round_trip"] and not report.passed["resample"]
    assert {d.path for d in report.round_trip} == {"enemies[0].hp"}
    assert report.summary()["round_trip"]["by_field"] == {"enemies[].hp": 3}


def test_a_text_field_and_an_omitted_field_are_not_compared():
    class Reworded(ToyLoader):
        omits = ("player",)

        def project(self, state: Any) -> dict[str, Any]:
            view = copy.deepcopy(state["view"])
            view["enemies"][0]["name"] = "Ratte"  # text may change wording
            view["player"]["gold"] = 0  # omitted, and named in the report
            view["not_in_the_schema"] = 1
            return view

    report = _check(Reworded())
    assert report.passed["round_trip"]
    assert report.summary()["omits"] == ["player"]


def test_the_draw_pile_is_compared_as_a_set_of_cards():
    """The referee sorts it by each card's whole text, which another engine
    cannot reproduce; a card that is not the game's still shows."""

    class OwnOrder(ToyLoader):
        swap: str | None = None

        def project(self, state: Any) -> dict[str, Any]:
            view = copy.deepcopy(state["view"])
            view["draw_pile"].reverse()
            if self.swap:
                view["draw_pile"][0]["id"] = self.swap
            return view

    assert _check(OwnOrder()).passed["round_trip"]
    wrong = OwnOrder()
    wrong.swap = "Z"
    assert not _check(wrong).passed["round_trip"]


def test_a_loader_that_steps_wrongly_fails_one_step():
    class Weak(ToyLoader):
        def step(self, state: Any, action: dict[str, Any]) -> Stepped | None:
            stepped = super().step(state, action)
            if stepped is not None:
                stepped.view["enemies"][0]["hp"] += 2  # deals 4, the game dealt 6
            return stepped

    report = _check(Weak())
    assert report.passed["round_trip"] and not report.passed["one_step"]
    assert report.summary()["one_step"]["desyncs"] == 2
    assert report.summary()["one_step"]["per_1000"] == pytest.approx(1000)


def test_a_loader_that_ignores_the_fill_seed_fails_resample():
    class Copying(ToyLoader):
        def load(self, observation: dict[str, Any], fill_seed: int, carry: Any) -> tuple[Any, Any]:
            return super().load(observation, 0, carry)

    report = _check(Copying())
    assert report.passed["round_trip"] and not report.passed["resample"]
    assert report.hidden_equal == report.resampled == 3


def test_a_loader_that_loads_nothing_passes_nothing():
    class Idle(ToyLoader):
        def supports(self, observation: dict[str, Any]) -> bool:
            return False

    assert _check(Idle()).passed == {"round_trip": False, "one_step": False, "resample": False}


def test_a_random_step_is_compared_outside_the_piles_and_reported_apart():
    """A step that drew from the sampled order may put another card in hand,
    but the cards of all piles together are still the game's."""

    class Drawing(ToyLoader):
        lose_a_card = False

        def step(self, state: Any, action: dict[str, Any]) -> Stepped | None:
            stepped = super().step(state, action)
            assert stepped is not None
            view = stepped.view
            # Swap the hand's first card with a drawn one: the sample's draw.
            if view["hand"] and not self.lose_a_card:
                view["hand"][0], view["draw_pile"][0] = view["draw_pile"][0], view["hand"][0]
            elif view["hand"]:
                view["hand"][0] = {**view["hand"][0], "id": "Z"}
            return Stepped(view, random=True)

    report = _check(Drawing())
    assert (report.random_steps, report.random_desyncs, report.stepped) == (2, 0, 0)
    assert not report.passed["one_step"], "no step was compared in full"
    losing = Drawing()
    losing.lose_a_card = True
    assert _check(losing).random_desyncs == 1


def test_a_recording_survives_the_file(tmp_path):
    path = tmp_path / "episode.jsonl"
    cf.write_recording(path, _toy_recording())
    assert cf.read_recording(path) == _toy_recording()


# ── the checks, on the referee's own episode ────────────────────────────────

KEY = "5b" * 32


def _recorded(decisions: int) -> tuple[dict[str, Any], list[Step]]:
    import referee_spike
    from spire_bench.replay_loader import record_episode

    rnd = random.Random(7)
    start = {
        "cmd": "start_run",
        "character": "Ironclad",
        "seed": "LOADER0",
        "ascension": 0,
        "act1": "roll",
        "rng_key": KEY,
    }

    def policy(obs: dict[str, Any]) -> dict[str, Any] | None:
        cmd = referee_spike.choose_legal(obs, rnd)
        return None if cmd is None else {"action": cmd["action"], "args": cmd.get("args") or {}}

    return start, record_episode(start, policy, max_decisions=decisions)


@pytest.mark.oracle
def test_the_referees_own_state_round_trips_and_steps_but_does_not_resample():
    from spire_bench.replay_loader import ReplayLoader

    start, recording = _recorded(30)
    assert any(s.observation["decision"] == "combat_play" for s in recording)
    loader = ReplayLoader(start, recording)
    try:
        report = cf.check(
            loader, recording, schema=cf.load_schema(sts2_client.GAME_VERSION), resample_every=6
        )
    finally:
        loader.close()
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": False}, summary
    assert report.loaded == len(recording) and report.stepped >= 8, summary
    # The key alone decides its hidden state: the fill seed changes nothing.
    assert report.hidden_equal == report.resampled > 0


@pytest.mark.oracle
def test_a_changed_public_field_is_caught_on_the_referees_episode():
    from spire_bench.replay_loader import ReplayLoader

    class OneLessGold(ReplayLoader):
        def project_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
            view = super().project_payload(payload)
            view["player"]["gold"] -= 1
            return view

    start, recording = _recorded(6)
    loader = OneLessGold(start, recording)
    try:
        report = cf.check(
            loader, recording, schema=cf.load_schema(sts2_client.GAME_VERSION), resample_every=99
        )
    finally:
        loader.close()
    assert not report.passed["round_trip"]
    assert {d.path for d in report.round_trip} == {"player.gold"}


@pytest.mark.oracle
@pytest.mark.slow
def test_a_reshuffled_draw_pile_passes_all_three_checks():
    """Hidden state that differs from the referee's, within what the
    observation fixes: the suite must not call that a loader bug."""
    from spire_bench.replay_loader import ReplayLoader

    start, recording = _recorded(60)
    loader = ReplayLoader(start, recording, shuffle=True)
    try:
        report = cf.check(
            loader, recording, schema=cf.load_schema(sts2_client.GAME_VERSION), resample_every=4
        )
    finally:
        loader.close()
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}, summary
    assert report.random_steps > 0, "no step drew from the reshuffled pile"
    assert report.random_desyncs == 0, summary


# ── the reference loader (spire_bench/reference_loader.py) ──────────────────


def test_an_omitted_path_covers_what_is_under_it_and_nothing_beside_it():
    omits = ("map", "removed_enemies", "player.hp_lost_this_turn")
    assert cf._omitted("map", omits)
    assert cf._omitted("map.rows[2][1].type", omits)
    assert cf._omitted("removed_enemies[0].intents[1].type", omits)
    assert cf._omitted("player.hp_lost_this_turn", omits)
    assert not cf._omitted("player.hp", omits)
    assert not cf._omitted("map_select", omits)
    assert not cf._omitted("enemies[0].hp", omits)


def _load(host: Any, observation: dict[str, Any], fill_seed: int) -> dict[str, Any]:
    return host.send(
        {"cmd": "load_public_state", "observation": observation, "fill_seed": fill_seed}
    )


def _fights(recording: list[Step]) -> list[Step]:
    return [s for s in recording if s.observation["decision"] == "combat_play" and s.action]


@pytest.mark.oracle
def test_a_referee_and_a_plain_host_refuse_to_load_a_state(game):
    """A referee that loaded states could be asked what a state hides."""
    from spire_bench.replay_loader import Host

    referee = Host("referee")
    try:
        reply = _load(referee, {"decision": "combat_play"}, 0)
    finally:
        referee.close()
    assert (reply["type"], reply["code"]) == ("error", "not_available"), reply
    game.start(seed="LOADER", character="Ironclad")
    reply = game.send({"cmd": "load_public_state", "observation": {}, "fill_seed": 0})
    assert reply["type"] == "error" and "STS2_KEYED_RNG" in reply["message"], reply


@pytest.mark.oracle
def test_the_view_shows_the_runs_ascension():
    """Monsters' moves and HP and the potion slots follow from it."""
    _, recording = _recorded(3)
    assert {s.observation["context"]["ascension"] for s in recording} == {0}


@pytest.mark.oracle
def test_the_reference_loader_rebuilds_a_fight_from_one_observation():
    from spire_bench.reference_loader import ReferenceLoader

    _, recording = _recorded(30)
    loader = ReferenceLoader()
    try:
        report = cf.check(
            loader, recording, schema=cf.load_schema(sts2_client.GAME_VERSION), resample_every=6
        )
    finally:
        loader.close()
    summary = report.summary()
    assert report.passed == {"round_trip": True, "one_step": True, "resample": True}, summary
    assert report.loaded >= 20 and report.stepped >= 8, summary
    assert report.hidden_equal == 0, "the fill seed changed no hidden state"
    assert "removed_enemies" in loader.omits  # what it does not rebuild is named
    assert loader.hosts_started <= 3, "a load should not need a host of its own"


@pytest.mark.oracle
def test_a_loaded_fight_has_the_past_the_view_counts():
    """Cards and powers read the fight's history (Lethality: the first Attack
    each turn), so a loaded fight has to hold what the view counts of it."""
    from spire_bench.reference_loader import start_host

    _, recording = _recorded(30)
    counts = (
        "cards_played_this_turn",
        "card_plays_finished_this_combat",
        "cards_drawn_this_combat",
        "unblocked_hits_this_combat",
        "hp_lost_this_turn",
        "powered_hits_this_turn",
        "discards_this_turn",
        "extra_turns_taken_this_combat",
    )
    late = [
        s.observation
        for s in _fights(recording)
        if sum(s.observation["player"]["cards_played_this_turn"])
        and s.observation["player"]["card_plays_finished_this_combat"]
        > sum(s.observation["player"]["cards_played_this_turn"])
    ]
    assert late, "no decision with plays this turn and on an earlier one"
    host = start_host("IRONCLAD", 0)
    try:
        for observation in late[:4]:
            loaded = _load(host, observation, 5)
            assert loaded.get("type") != "error", loaded
            assert {k: loaded["player"][k] for k in counts} == {
                k: observation["player"][k] for k in counts
            }
    finally:
        host.close()


@pytest.mark.oracle
def test_a_loaded_state_depends_on_the_observation_and_the_fill_seed_alone():
    """The same load on a new host and on one that loaded and played other
    states first: the whole payload, and the payload after a step."""
    from spire_bench.reference_loader import start_host

    _, recording = _recorded(30)
    fights = _fights(recording)
    assert len(fights) >= 12
    used = start_host("IRONCLAD", 0)
    try:
        for step in fights[:4]:
            _load(used, step.observation, 7)
            assert used.send({"cmd": "action", **step.action})["decision"] == "combat_play"
        for step in (fights[5], fights[11]):
            fresh = start_host("IRONCLAD", 0)
            try:
                want = (
                    _load(fresh, step.observation, 3),
                    fresh.send({"cmd": "action", **step.action}),
                )
            finally:
                fresh.close()
            got = _load(used, step.observation, 3), used.send({"cmd": "action", **step.action})
            assert got == want
            assert want[0]["decision"] == "combat_play" and "load_report" in want[0]
    finally:
        used.close()


@pytest.mark.oracle
def test_the_fill_seed_orders_the_draw_pile_and_nothing_the_view_shows():
    from spire_bench.reference_loader import start_host

    _, recording = _recorded(30)
    observation = next(
        s.observation for s in _fights(recording) if len(s.observation["draw_pile"]) >= 4
    )
    host = start_host("IRONCLAD", 0)
    try:
        orders = set()
        for seed in range(6):
            state = _load(host, observation, seed)
            cards = [card["id"] for card in state["draw_pile"]]
            assert sorted(cards) == sorted(card["id"] for card in observation["draw_pile"])
            assert [card["id"] for card in state["hand"]] == [
                card["id"] for card in observation["hand"]
            ]
            orders.add(tuple(cards))
    finally:
        host.close()
    assert len(orders) > 1


@pytest.mark.oracle
def test_a_load_is_refused_for_a_screen_or_a_run_it_cannot_rebuild():
    from spire_bench.reference_loader import start_host

    _, recording = _recorded(30)
    fight = _fights(recording)[0].observation
    host = start_host("IRONCLAD", 0)
    try:
        reply = _load(host, recording[0].observation, 0)
        assert reply["type"] == "error" and "combat_play only" in reply["message"], reply
        other = copy.deepcopy(fight)
        other["context"]["ascension"] = 10
        reply = _load(host, other, 0)
        assert reply["type"] == "error" and "ascension" in reply["message"], reply
        other = copy.deepcopy(fight)
        other["player"]["character"] = "SILENT"
        reply = _load(host, other, 0)
        assert reply["type"] == "error" and "SILENT" in reply["message"], reply
        assert _load(host, fight, 0)["decision"] == "combat_play"
    finally:
        host.close()
