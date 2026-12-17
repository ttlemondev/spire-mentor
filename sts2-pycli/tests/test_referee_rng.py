"""Referee mode of the headless host: keyed RNG, escape audit, locked commands.

The benchmark referee (Spire Bench) runs the real game with randomness a client
cannot predict. These tests pin the properties the design rests on.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import time

import pytest
import referee_spike
import sts2_client

pytestmark = pytest.mark.oracle

KEY = "11" * 32
OTHER_KEY = "22" * 32


class Host:
    """A raw headless process, for commands the spike driver does not send."""

    def __init__(self, *, referee: bool, diag: bool = True, keyed: bool = False):
        env = os.environ.copy()
        env.pop("STS2_REFEREE", None)
        env.pop("STS2_REFEREE_DIAG", None)
        env.pop("STS2_KEYED_RNG", None)
        if keyed:
            env["STS2_KEYED_RNG"] = "1"
        if referee:
            env["STS2_REFEREE"] = "1"
            if diag:
                env["STS2_REFEREE_DIAG"] = "1"
        self.proc = subprocess.Popen(
            sts2_client.headless_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=env,
            cwd=sts2_client.REPO_ROOT,
        )
        self.ready = self._read()

    def _read(self) -> dict:
        while True:
            line = self.proc.stdout.readline()
            assert line, "EOF from game process"
            if line.startswith("{"):
                return json.loads(line)

    def send(self, **cmd) -> dict:
        self.proc.stdin.write(json.dumps(cmd) + "\n")
        self.proc.stdin.flush()
        return self._read()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.proc.kill()
        self.proc.wait()


def _play(key: str, **kw):
    return referee_spike.play(character="Ironclad", ascension=10, label="T0", key_hex=key, **kw)


def test_the_same_key_and_actions_reproduce_the_game_and_another_key_does_not():
    first = _play(KEY)
    assert "error" not in first and "fault" not in first, first
    assert first["draws"] > 0
    # Every field the host sent in this run was classified as public or hidden.
    assert first["unclassified_fields"] == []
    # And the rest of the view contract held: types, required fields, and no
    # value that was only in a text (tests/test_view_contract.py).
    assert first["mistyped_fields"] == []
    assert first["missing_fields"] == []
    assert first["text_only_vars"] == []

    again = _play(KEY, actions=first["actions"])
    assert again["digest"] == first["digest"]

    # Same public seed label, different secret: the label alone decides nothing.
    other = _play(OTHER_KEY)
    assert "fault" not in other, other
    assert other["digest"] != first["digest"]


def test_the_audit_reports_a_draw_that_bypassed_the_patches(monkeypatch):
    # Negative control: with NextInt left unpatched its draws reach the game's
    # own generator, which is exactly what an inlined call would do.
    monkeypatch.setenv("STS2_REFEREE_SELFTEST_SKIP", "NextInt")
    run = _play(KEY)
    assert "rng escape" in run.get("fault", ""), run


@pytest.mark.parametrize(
    "cmd",
    [
        {"cmd": "get_state"},
        {"cmd": "get_map"},
        {"cmd": "rng_probe", "seed": "X"},
        {"cmd": "set_draw_order", "order": []},
        {"cmd": "dump_rooms"},
        {"cmd": "load_save", "path": "/nonexistent"},
        {"cmd": "legal_actions"},
    ],
    ids=lambda c: c["cmd"],
)
def test_referee_mode_refuses_commands_that_read_or_set_hidden_state(cmd):
    with Host(referee=True) as host:
        assert host.ready["referee"] is True
        reply = host.send(**cmd)
        assert reply == {"type": "error", "code": "not_available"}


def test_referee_mode_refuses_a_run_without_a_key():
    with Host(referee=True) as host:
        reply = host.send(cmd="start_run", character="Ironclad", seed="T0")
        assert reply == {"type": "error", "code": "bad_request"}


def test_a_default_host_is_not_in_referee_mode():
    with Host(referee=False) as host:
        assert host.ready["referee"] is False


def _chi_square(counts: list[int]) -> float:
    expected = sum(counts) / len(counts)
    return sum((c - expected) ** 2 / expected for c in counts)


def test_keyed_draws_are_uniform_through_the_games_own_rng_api():
    samples = 100_000
    with Host(referee=True) as host:
        got = host.send(cmd="referee_selftest", rng_key=KEY, samples=samples)
    assert got["type"] == "referee_selftest"
    # One counter step per draw: int + bool + float + the shuffle's own draws.
    # From v0.113.0 the shuffle draws once (a child Rng's seed) and runs its
    # four swaps on that child stream.
    per_sample = 4 if sts2_client.GAME_VERSION in ("v0.113.0", "v0.114.0", "v0.115.0") else 7
    assert got["counter"] >= samples * per_sample
    # Critical values at p = 0.001. The key is fixed, so this cannot flake.
    for name, critical in [
        ("next_int_10", 27.88),
        ("next_float_decile", 27.88),
        ("shuffle5_first", 18.47),
        ("next_bool", 10.83),
    ]:
        assert sum(got[name]) == samples, name
        assert _chi_square(got[name]) < critical, (name, got[name])


# ── The player-visible view ─────────────────────────────────────────────────


def _combat_payload() -> dict:
    """A real combat decision from a default host: hidden state included."""
    with Host(referee=False) as host:
        state = host.send(cmd="start_run", character="Ironclad", seed="VIEW1", ascension=0)
        rnd = referee_spike.random.Random("VIEW1")
        for _ in range(60):
            if state.get("decision") == "combat_play" and len(state.get("draw_pile", [])) >= 3:
                return state
            state = host.send(**referee_spike.choose(state, rnd))
    raise AssertionError("no combat decision with a draw pile reached")


def _project(payload: dict) -> dict:
    with Host(referee=True) as host:
        reply = host.send(cmd="referee_project", payload=payload)
        stats = host.send(cmd="referee_stats")
    view = json.loads(reply["view"])
    view["_unclassified"] = stats["unclassified_fields"]
    return view


def test_the_view_drops_hidden_state_from_a_real_combat_payload():
    raw = _combat_payload()
    # The default host really does carry these; otherwise the test proves nothing.
    assert "rng" in raw and "ai" in raw["enemies"][0] and "move_state" in raw["enemies"][0]
    assert [c["index"] for c in raw["draw_pile"]] == list(range(len(raw["draw_pile"])))

    view = _project(raw)
    assert view["_unclassified"] == []
    assert "rng" not in view
    for enemy in view["enemies"]:
        assert "ai" not in enemy and "move_state" not in enemy
        assert "hp" in enemy and "intents" in enemy
    assert all("index" not in card for card in view["draw_pile"])
    # Public facts survive: the pile's contents, the hand, the player.
    assert sorted(c["id"] for c in view["draw_pile"]) == sorted(c["id"] for c in raw["draw_pile"])
    assert [c["id"] for c in view["hand"]] == [c["id"] for c in raw["hand"]]
    assert view["player"]["hp"] == raw["player"]["hp"]


def test_an_attack_shows_its_bestiary_base_damage():
    # GH #1708: the base a player knows from the bestiary, beside the shown
    # number that floors at 0 under Strength loss.
    raw = _combat_payload()
    attacks = [
        i for e in raw["enemies"] for i in e.get("intents") or [] if i.get("type") == "Attack"
    ]
    assert attacks, "the payload has no attack; the test proves nothing"
    assert all(isinstance(i.get("base_damage"), int) for i in attacks)
    view = _project(raw)
    assert view["_unclassified"] == []
    shown = [
        i for e in view["enemies"] for i in e.get("intents") or [] if i.get("type") == "Attack"
    ]
    assert [i["base_damage"] for i in shown] == [i["base_damage"] for i in attacks]


def test_a_status_intent_shows_its_card_count(game):
    # The game draws the number of status cards on a status intent
    # (NIntent.UpdateVisuals, FORMAT_STATUS_CARD_COUNT). Slimed Berserker
    # opens with Vomit Ichor, a StatusIntent(10), on every build.
    state = game.start(character="Ironclad", seed="STATUSCOUNT")
    game.skip_neow(state)
    r = game.set_player(hp=70, max_hp=80, deck=["DEFEND_IRONCLAD"] * 5, relics=[], potions=[])
    assert r.get("type") != "error", r
    view = game.enter_room("combat", encounter="SLIMED_BERSERKER_NORMAL")
    intents = [i for e in view["enemies"] for i in e.get("intents") or []]
    assert [i["type"] for i in intents] == ["StatusCard"], intents
    assert intents[0].get("card_count") == 10
    projected = _project(view)
    assert projected["_unclassified"] == []
    shown = [i for e in projected["enemies"] for i in e.get("intents") or []]
    assert [i.get("card_count") for i in shown] == [10]


def test_a_hidden_intent_is_sent_like_no_intent():
    # HiddenIntent draws no icon, number or tooltip: the screen shows the
    # same as for a move with no intents, so the view does too.
    raw = _combat_payload()
    shown = [i["type"] for i in raw["enemies"][0].get("intents") or []]
    assert shown, "the enemy shows an intent; the test proves nothing"
    raw["enemies"][0]["intents"].append({"type": "Hidden"})
    view = _project(raw)
    assert view["_unclassified"] == []
    assert [i["type"] for i in view["enemies"][0]["intents"]] == shown
    raw["enemies"][0]["intents"] = [{"type": "Hidden"}]
    view = _project(raw)
    assert view["_unclassified"] == []
    assert "intents" not in view["enemies"][0]


def _in_hand(view: dict, card: str) -> int | None:
    return next((i for i, c in enumerate(view.get("hand") or []) if c["id"] == card), None)


def test_a_card_put_on_top_is_a_known_position_until_drawn(game):
    # GH #1710: Headbutt puts a discarded card on top of the draw pile; a
    # player knows it is the next draw, so the view says so.
    state = game.start(character="Ironclad", seed="KNOWNTOP1710")
    game.skip_neow(state)
    r = game.set_player(
        hp=70, max_hp=80, deck=["HEADBUTT", "BASH", *["DEFEND_IRONCLAD"] * 3], relics=[], potions=[]
    )
    assert r.get("type") != "error", r
    view = game.enter_room("combat", encounter="SHRINKER_BEETLE_WEAK")
    # A five-card deck is the first hand on every build. A larger one dealt
    # Headbutt and Bash into different hands on v0.113.0, every turn.
    assert _in_hand(view, "CARD.HEADBUTT") is not None, view.get("hand")
    assert _in_hand(view, "CARD.BASH") is not None, view.get("hand")
    assert not view.get("draw_pile_top"), "nothing placed yet"
    view = game.play_card(_in_hand(view, "CARD.BASH"), 0)
    view = game.play_card(_in_hand(view, "CARD.HEADBUTT"), 0)
    if view.get("decision") == "card_select":
        pick = next(i for i, c in enumerate(view["cards"]) if c["id"] == "CARD.BASH")
        view = game.select_cards(str(pick))
    assert view.get("decision") == "combat_play", view.get("decision")
    assert [c["id"] for c in view.get("draw_pile_top") or []] == ["CARD.BASH"]
    assert view["draw_pile"][0]["id"] == "CARD.BASH"

    projected = _project(view)
    assert projected["_unclassified"] == []
    assert [c["id"] for c in projected["draw_pile_top"]] == ["CARD.BASH"]
    assert projected["draw_pile"][0]["id"] == "CARD.BASH", "the known card keeps its index"

    view = game.end_turn()
    assert _in_hand(view, "CARD.BASH") is not None, "the known top card is drawn"
    assert not view.get("draw_pile_top"), "and is no longer in the pile"


def test_a_random_insert_keeps_the_known_top_card(game):
    # GH #1797: a card shuffled in at a random spot most likely lands below
    # the card a player put on top, and the player still plans with it there;
    # the engine's belief keeps the pin through a random insert, so the
    # host's does too. Headbutt puts a played Reave on top, then a second
    # Reave shuffles Souls into the draw pile at random spots.
    state = game.start(character="Ironclad", seed="KNOWNTOP1797")
    game.skip_neow(state)
    r = game.set_player(
        hp=70,
        max_hp=80,
        deck=["HEADBUTT", "REAVE", "REAVE", *["DEFEND_IRONCLAD"] * 2],
        relics=[],
        potions=[],
    )
    assert r.get("type") != "error", r
    view = game.enter_room("combat", encounter="SHRINKER_BEETLE_WEAK")
    view = game.play_card(_in_hand(view, "CARD.REAVE"), 0)
    view = game.play_card(_in_hand(view, "CARD.HEADBUTT"), 0)
    if view.get("decision") == "card_select":
        pick = next(i for i, c in enumerate(view["cards"]) if c["id"] == "CARD.REAVE")
        view = game.select_cards(str(pick))
    assert [c["id"] for c in view.get("draw_pile_top") or []] == ["CARD.REAVE"]
    n_draw = len(view["draw_pile"])
    view = game.play_card(_in_hand(view, "CARD.REAVE"), 0)
    assert view.get("decision") == "combat_play", view.get("decision")
    assert len(view["draw_pile"]) > n_draw, "Reave shuffled nothing in; the test proves nothing"
    assert [c["id"] for c in view.get("draw_pile_top") or []] == ["CARD.REAVE"]
    projected = _project(view)
    assert projected["_unclassified"] == []
    assert [(c["id"], c["index"]) for c in projected["draw_pile_top"]] == [("CARD.REAVE", 0)]
    assert projected["draw_pile"][0]["id"] == "CARD.REAVE", "sent at its believed place"


def test_a_strike_shows_the_replay_soldiers_stew_gave_it(game):
    # Soldier's Stew gives every Strike card +1 replay for the fight; the
    # card shows it, and a board rebuilt without it previews (and plays)
    # one hit short (Spire Bench seeds 170000026, 170000058).
    state = game.start(character="Ironclad", seed="STEWREPLAY")
    game.skip_neow(state)
    r = game.set_player(
        hp=70,
        max_hp=80,
        deck=["STRIKE_IRONCLAD"] * 3 + ["DEFEND_IRONCLAD"] * 2,
        relics=[],
        potions=["SOLDIERS_STEW"],
    )
    assert r.get("type") != "error", r
    view = game.enter_room("combat", encounter="SHRINKER_BEETLE_WEAK")
    strikes = [c for c in view["hand"] if c["id"] == "CARD.STRIKE_IRONCLAD"]
    assert strikes and all("base_replay_count" not in c for c in strikes)
    view = game.use_potion(0)
    strikes = [c for c in view["hand"] if c["id"] == "CARD.STRIKE_IRONCLAD"]
    assert strikes and all(c.get("base_replay_count") == 1 for c in strikes), strikes
    assert all(
        "base_replay_count" not in c for c in view["hand"] if c["id"] == "CARD.DEFEND_IRONCLAD"
    )
    projected = _project(view)
    assert projected["_unclassified"] == []
    assert all(
        c.get("base_replay_count") == 1
        for c in projected["hand"]
        if c["id"] == "CARD.STRIKE_IRONCLAD"
    )


def test_the_view_carries_the_hits_the_player_took(game):
    # GH #1712: Tear Asunder's hit count and Spite's "lost HP this turn" are
    # history scans a rebuilt board cannot redo; the board sends them.
    state = game.start(character="Ironclad", seed="SEATHIST1712")
    game.skip_neow(state)
    r = game.set_player(hp=70, max_hp=80, deck=["STRIKE_IRONCLAD"] * 10, relics=[], potions=[])
    assert r.get("type") != "error", r
    view = game.enter_room("combat", encounter="SHRINKER_BEETLE_WEAK")
    assert view["player"]["unblocked_hits_this_combat"] == 0
    hp = view["player"]["hp"]
    for _ in range(4):
        view = game.end_turn()
        if view["player"]["hp"] < hp:
            break
    assert view["player"]["hp"] < hp, "the beetle hit the player"
    assert view["player"]["unblocked_hits_this_combat"] >= 1
    assert view["player"]["hp_lost_this_turn"] is False, "the hit came on the enemy's turn"
    projected = _project(view)
    assert projected["_unclassified"] == []
    assert (
        projected["player"]["unblocked_hits_this_combat"]
        == view["player"]["unblocked_hits_this_combat"]
    )


def test_the_view_counts_whispering_earrings_auto_plays(game):
    # GH #1907: Gold Axe scales on every finished play this combat
    # (`CardPlaysFinished`), and Whispering Earring's turn-1 auto-plays finish
    # before the fight's first screen, so a rebuilt board missed them (corpus
    # seeds 180000541, 180001899). 3 + 1 energy pays for four 1-cost Defends.
    state = game.start(character="Ironclad", seed="EARRING1907")
    game.skip_neow(state)
    r = game.set_player(
        hp=80, max_hp=80, deck=["DEFEND_IRONCLAD"] * 10, relics=["WHISPERING_EARRING"], potions=[]
    )
    assert r.get("type") != "error", r
    view = game.enter_room("combat", encounter="SHRINKER_BEETLE_WEAK")
    assert view["player"]["card_plays_finished_this_combat"] == 4
    projected = _project(view)
    assert projected["_unclassified"] == []
    assert projected["player"]["card_plays_finished_this_combat"] == 4


def test_the_view_does_not_depend_on_the_draw_order():
    raw = _combat_payload()
    assert len({c["id"] for c in raw["draw_pile"]}) > 1, "need a pile whose order is visible"
    shuffled = json.loads(json.dumps(raw))
    shuffled["draw_pile"].reverse()
    for i, card in enumerate(shuffled["draw_pile"]):
        card["index"] = i
    assert _project(shuffled) == _project(raw)


def test_a_field_nobody_classified_is_dropped_and_reported():
    raw = _combat_payload()
    raw["next_turn_draws"] = ["CARD.BASH"]
    raw["enemies"][0]["secret_plan"] = {"move": "X"}
    view = _project(raw)
    assert "next_turn_draws" not in view
    assert "secret_plan" not in view["enemies"][0]
    assert view["_unclassified"] == ["enemies[].secret_plan", "next_turn_draws"]


def test_a_map_decision_carries_the_whole_act_map():
    with Host(referee=True) as host:
        state = host.send(
            cmd="start_run", character="Ironclad", seed="VIEW2", ascension=0, rng_key=KEY
        )
        rnd = referee_spike.random.Random("VIEW2")
        for _ in range(40):
            if state.get("decision") == "map_select":
                break
            # The player can open the map at any time: Neow, fights, rewards.
            assert state["map"]["rows"] and state["map"]["boss"], state.get("decision")
            state = host.send(**referee_spike.choose(state, rnd))
    assert state["decision"] == "map_select"
    assert len(state["map"]["rows"]) > 5
    assert {"col", "row", "type", "children"} <= set(state["map"]["rows"][0][0])
    reachable = {(c["col"], c["row"]) for c in state["choices"]}
    on_map = {(n["col"], n["row"]) for row in state["map"]["rows"] for n in row}
    assert reachable <= on_map


def _visible(state: dict) -> dict:
    """What both views show of a position: the player, the hand, the enemies."""
    player = state.get("player") or {}
    return {
        "decision": state.get("decision"),
        "hp": player.get("hp"),
        "gold": player.get("gold"),
        "deck": sorted(str(c.get("id")) for c in player.get("deck") or []),
        "relics": [r.get("id") for r in player.get("relics") or []],
        "hand": [c.get("id") for c in state.get("hand") or []],
        "enemies": [(e.get("id"), e.get("hp")) for e in state.get("enemies") or []],
        "options": [o.get("text_key") for o in state.get("options") or []],
        "cards": [c.get("id") for c in state.get("cards") or []],
    }


def test_a_keyed_host_plays_the_referees_game_with_the_full_view():
    # The paired control arm: same key, same label, same actions -> the same
    # game, but the keyed host shows the state the referee withholds.
    with Host(referee=True, diag=False) as ref, Host(referee=False, keyed=True) as full:
        assert full.ready["keyed_rng"] is True and full.ready["referee"] is False
        start = {"cmd": "start_run", "character": "Ironclad", "seed": "PAIR1", "ascension": 0}
        a = ref.send(**start, rng_key=KEY)
        b = full.send(**start, rng_key=KEY)
        rnd = referee_spike.random.Random("PAIR1")
        steps = fights = 0
        while a.get("decision") not in (None, "game_over") and steps < 300:
            assert _visible(a) == _visible(b), (steps, _visible(a), _visible(b))
            if a.get("decision") == "combat_play":
                fights += 1
                # The full view keeps what the referee withholds.
                assert "move_state" in b["enemies"][0] and "move_state" not in a["enemies"][0]
            cmd = referee_spike.choose_legal(a, rnd)
            a, b = ref.send(**cmd), full.send(**cmd)
            steps += 1
        assert steps > 40 and fights > 5, (steps, fights)


def test_a_keyed_host_needs_a_key():
    with Host(referee=False, keyed=True) as host:
        got = host.send(cmd="start_run", character="Ironclad", seed="PAIR2", ascension=0)
    assert got["type"] == "error" and got["code"] == "bad_request"


# ── Legal actions and error codes ───────────────────────────────────────────


def _referee_run(host: Host, label: str, ascension: int = 0) -> dict:
    return host.send(
        cmd="start_run", character="Ironclad", seed=label, ascension=ascension, rng_key=KEY
    )


def _advance_to(host: Host, state: dict, decision: str, label: str) -> dict:
    rnd = referee_spike.random.Random(label)
    for _ in range(80):
        if state.get("decision") == decision:
            return state
        state = host.send(**referee_spike.choose_legal(state, rnd))
    raise AssertionError(f"never reached {decision}")


def test_every_observation_lists_its_legal_actions_and_they_are_accepted():
    run = _play(KEY)
    # The random-legal policy sent only listed actions; none was refused and no
    # decision came without one.
    assert "error" not in run, run
    assert run.get("errors", 0) == 0, run.get("refused")
    assert run["steps"] > 5


def test_an_action_that_is_not_listed_never_reaches_the_game():
    with Host(referee=True) as host:
        state = _advance_to(host, _referee_run(host, "LEGAL1"), "combat_play", "LEGAL1")
        listed = state["legal_actions"]
        assert {"action": "end_turn"} in listed
        for bad in [
            {"action": "play_card", "args": {"card_index": 99}},
            {"action": "select_map_node", "args": {"col": 0, "row": 0}},
            {"action": "proceed"},
            {"action": "end_turn", "args": {"extra": 1}},
        ]:
            assert bad not in listed
            assert host.send(cmd="action", **bad) == {"type": "error", "code": "illegal_action"}
        # The decision is untouched: a listed action still applies.
        after = host.send(cmd="action", action="end_turn")
        assert after["type"] == "decision"


def test_a_card_selection_is_listed_as_a_choice_and_checked():
    payload = {
        "type": "decision",
        "decision": "card_select",
        "cards": [{"index": 0, "id": "A"}, {"index": 1, "id": "B"}, {"index": 2, "id": "C"}],
        "min_select": 2,
        "max_select": 2,
        "cancelable": False,
    }
    with Host(referee=True) as host:
        view = json.loads(host.send(cmd="referee_project", payload=payload, record=True)["view"])
        assert view["legal_actions"] == [
            {"action": "select_cards", "choose": {"from": [0, 1, 2], "min": 2, "max": 2}}
        ]

        def refused(indices: str) -> bool:
            reply = host.send(cmd="action", action="select_cards", args={"indices": indices})
            return reply == {"type": "error", "code": "illegal_action"}

        assert refused("0") and refused("0,0") and refused("0,5") and refused("0,1,2")
        # A well-formed pick passes the check and reaches the host, which has
        # no run in this test and answers with its own refusal.
        reply = host.send(cmd="action", action="select_cards", args={"indices": "0,2"})
        assert reply == {"type": "error", "code": "rejected"}


@pytest.mark.parametrize(
    "cmd",
    [
        {"cmd": "referee_stats"},
        {"cmd": "referee_selftest", "rng_key": OTHER_KEY, "samples": 10},
        {"cmd": "referee_project", "payload": {"type": "decision", "decision": "game_over"}},
        {"cmd": "host_faults"},
    ],
    ids=lambda c: c["cmd"],
)
def test_a_scoring_worker_refuses_the_operator_diagnostics(cmd):
    with Host(referee=True, diag=False) as host:
        assert host.send(**cmd) == {"type": "error", "code": "not_available"}


def test_projecting_a_payload_does_not_change_what_is_legal():
    forged = {
        "type": "decision",
        "decision": "map_select",
        "choices": [{"col": 0, "row": 0, "type": "Monster"}],
    }
    with Host(referee=True) as host:
        state = _advance_to(host, _referee_run(host, "LEGAL2"), "combat_play", "LEGAL2")
        view = json.loads(host.send(cmd="referee_project", payload=forged)["view"])
        forged_action = {"action": "select_map_node", "args": {"col": 0, "row": 0}}
        assert forged_action in view["legal_actions"]
        assert forged_action not in state["legal_actions"]
        assert host.send(cmd="action", **forged_action) == {
            "type": "error",
            "code": "illegal_action",
        }
        assert host.send(cmd="action", action="end_turn")["type"] == "decision"


def test_errors_carry_a_code_and_no_text():
    with Host(referee=True) as host:
        host.proc.stdin.write("this is not json\n")
        host.proc.stdin.flush()
        assert host._read() == {"type": "error", "code": "bad_request"}


# ── The second boss ─────────────────────────────────────────────────────────


def _map_payload(choices: list[dict]) -> dict:
    node = {"col": 3, "row": 16, "type": "Boss", "children": [], "visited": False, "current": False}
    return {
        "type": "decision",
        "decision": "map_select",
        "choices": choices,
        "map": {
            "rows": [[{"col": 1, "row": 1, "type": "Monster", "children": []}], [node]],
            "boss": {"col": 3, "row": 15, "type": "Boss", "id": "FIRST", "name": "First"},
            "second_boss": {"col": 3, "row": 16, "type": "Boss", "id": "SECOND", "name": "Second"},
        },
    }


def test_the_second_boss_is_sent_from_act_entry():
    # GH #1662: the game shows both A10 act-3 bosses from act entry (top bar
    # and map), so the view names the second before the first falls.
    with Host(referee=True) as host:
        early = host.send(
            cmd="referee_project", payload=_map_payload([{"col": 1, "row": 1, "type": "Monster"}])
        )
    early_map = json.loads(early["view"])["map"]
    assert early_map["boss"]["id"] == "FIRST"
    assert early_map["second_boss"]["id"] == "SECOND"
    assert any((n["col"], n["row"]) == (3, 16) for row in early_map["rows"] for n in row)


# ── Where the headless host used to depart from the game ────────────────────


def test_trial_double_down_abandons_the_run(monkeypatch):
    # In the game the option opens the abandon-run confirm; Yes ends the run.
    # The default host can force the event, so the rule is tested there.
    monkeypatch.setenv("STS2_TRIAL_DOUBLE_DOWN_ABANDONS", "1")
    with Host(referee=False) as host:
        host.send(cmd="start_run", character="Ironclad", seed="TRIAL1", ascension=0)
        state = host.send(cmd="enter_room", type="event", event="TRIAL")
        for _ in range(4):
            options = {o["text_key"].rsplit(".", 1)[-1]: o["index"] for o in state["options"]}
            if "DOUBLE_DOWN" in options:
                break
            state = host.send(
                cmd="action", action="choose_option", args={"option_index": options["REJECT"]}
            )
        over = host.send(
            cmd="action", action="choose_option", args={"option_index": options["DOUBLE_DOWN"]}
        )
    assert over["decision"] == "game_over"
    assert over["victory"] is False and over["abandoned"] is True


def _enter_crystal_sphere(host: Host) -> dict:
    host.send(cmd="start_run", character="Ironclad", seed="SPHERE1", ascension=0)
    state = host.send(cmd="enter_room", type="event", event="CRYSTAL_SPHERE")
    return host.send(
        cmd="action", action="choose_option", args={"option_index": state["options"][0]["index"]}
    )


def test_the_crystal_sphere_is_played_by_the_client(monkeypatch):
    # In the game the player chooses where to dig. The default host digs a
    # fixed pattern itself; referee mode must hand over each divination.
    monkeypatch.setenv("STS2_CRYSTAL_SPHERE_INTERACTIVE", "1")
    with Host(referee=False) as host:
        state = _enter_crystal_sphere(host)
        assert state["decision"] == "crystal_sphere"
        left = state["divinations_left"]
        assert left >= 3 and len(state["cells"]) == 121
        gold_before = state["player"]["gold"]

        clear = next(c for c in state["cells"] if not c["hidden"])
        refused = host.send(
            cmd="action", action="crystal_sphere_click", args={"x": clear["x"], "y": clear["y"]}
        )
        assert refused["type"] == "error"

        seen = []
        for x, y in [(1, 3), (4, 3), (7, 3), (1, 6), (4, 6), (7, 6)][:left]:
            assert state["decision"] == "crystal_sphere"
            # A fogged cell tells the client nothing about what lies under it.
            assert all("item" not in c for c in state["cells"] if c["hidden"])
            state = host.send(
                cmd="action", action="crystal_sphere_click", args={"x": x, "y": y, "tool": "big"}
            )
            if state["decision"] == "crystal_sphere":
                assert state["divinations_left"] == left - len(seen) - 1
                seen.append(sum(not c["hidden"] for c in state["cells"]))
        # Each 3x3 dig cleared cells, and the minigame ended with the last one.
        assert seen == sorted(seen) and seen[0] > 24
        assert state["decision"] != "crystal_sphere"
        assert state["player"]["gold"] != gold_before or state["decision"] == "card_reward"


def test_crystal_sphere_clicks_are_listed_for_fogged_cells_only(monkeypatch):
    monkeypatch.setenv("STS2_CRYSTAL_SPHERE_INTERACTIVE", "1")
    with Host(referee=False) as host:
        raw = _enter_crystal_sphere(host)
    view = _project(raw)
    assert view["_unclassified"] == []
    fogged = {(c["x"], c["y"]) for c in view["cells"] if c["hidden"]}
    listed = {(a["args"]["x"], a["args"]["y"], a["args"]["tool"]) for a in view["legal_actions"]}
    assert listed == {(x, y, tool) for x, y in fogged for tool in ("big", "small")}


SWEEP = [(1, 3), (4, 3), (7, 3), (1, 6), (4, 6), (7, 6)]  # CrystalSphereSweepCenters


def _after_the_sphere(state: dict) -> dict:
    """What the sphere left behind, without the fields that name the moment."""
    return {k: state.get(k) for k in ("decision", "player", "cards", "rewards", "options")}


@pytest.mark.parametrize("option", [0, 1])
def test_the_old_sweep_as_decisions_pays_what_the_auto_play_pays(monkeypatch, option):
    # GH #1364: the decision path is the same minigame. The host's own cells,
    # clicked one by one by the client, leave the run exactly where the
    # auto-play leaves it: same gold, relics, potions, deck and next screen.
    def enter(host: Host) -> dict:
        host.send(cmd="start_run", character="Ironclad", seed="SPHERE1", ascension=0)
        state = host.send(cmd="enter_room", type="event", event="CRYSTAL_SPHERE")
        return host.send(
            cmd="action",
            action="choose_option",
            args={"option_index": state["options"][option]["index"]},
        )

    monkeypatch.delenv("STS2_CRYSTAL_SPHERE_INTERACTIVE", raising=False)
    with Host(referee=False) as host:
        auto = enter(host)
    assert auto["decision"] != "crystal_sphere"

    monkeypatch.setenv("STS2_CRYSTAL_SPHERE_INTERACTIVE", "1")
    with Host(referee=False) as host:
        state = enter(host)
        total = state["divinations_total"]
        assert total == state["divinations_left"] and total in (3, 6)
        for x, y in SWEEP[:total]:
            assert state["decision"] == "crystal_sphere"
            assert state["divinations_total"] == total
            state = host.send(
                cmd="action", action="crystal_sphere_click", args={"x": x, "y": y, "tool": "big"}
            )
    assert _after_the_sphere(state) == _after_the_sphere(auto)


def test_the_small_tool_clears_one_cell_for_one_divination(monkeypatch):
    # A choice we would not make is still the client's to make (GH #1364).
    monkeypatch.setenv("STS2_CRYSTAL_SPHERE_INTERACTIVE", "1")
    with Host(referee=False) as host:
        state = _enter_crystal_sphere(host)
        left = state["divinations_left"]
        fogged = [(c["x"], c["y"]) for c in state["cells"] if c["hidden"]]
        # A corner: the last cell any policy of ours would spend a divination on.
        x, y = max(fogged, key=lambda c: (c[0] + c[1], c))
        after = host.send(
            cmd="action", action="crystal_sphere_click", args={"x": x, "y": y, "tool": "small"}
        )
        assert after["decision"] == "crystal_sphere"
        assert after["divinations_left"] == left - 1
        now_fogged = {(c["x"], c["y"]) for c in after["cells"] if c["hidden"]}
        assert set(fogged) - now_fogged == {(x, y)}

        bad = host.send(
            cmd="action", action="crystal_sphere_click", args={"x": 0, "y": 0, "tool": "huge"}
        )
        assert bad["type"] == "error"


def test_the_reference_driver_plays_the_sphere_to_the_end(monkeypatch):
    monkeypatch.setenv("STS2_CRYSTAL_SPHERE_INTERACTIVE", "1")
    rnd = random.Random(0)
    with Host(referee=False) as host:
        state = _enter_crystal_sphere(host)
        clicks = 0
        while state.get("decision") == "crystal_sphere":
            cmd = referee_spike.choose(state, rnd)
            assert cmd["action"] == "crystal_sphere_click"
            state = host.send(**cmd)
            assert state["type"] != "error"
            clicks += 1
        assert clicks in (3, 6)
        # On this seed the digger uncovers a card reward on every build (two
        # on v0.111.0 and v0.113.0). Handing one out
        # used to block the game thread: no reply to the last click (GH #1364).
        assert state["decision"] == "card_reward"
        picks = 0
        while state["decision"] == "card_reward":
            deck = len(state["player"]["deck"])
            state = host.send(cmd="action", action="select_card_reward", args={"card_index": 0})
            assert state["type"] != "error"
            assert len(state["player"]["deck"]) == deck + 1
            picks += 1
        assert picks >= 1


def test_the_referee_view_keeps_the_starting_count_and_lists_both_tools(monkeypatch):
    # Referee mode refuses enter_room, so the raw state comes from a default
    # host with the flag referee mode sets, and goes through its projection.
    monkeypatch.setenv("STS2_CRYSTAL_SPHERE_INTERACTIVE", "1")
    with Host(referee=False) as host:
        raw = _enter_crystal_sphere(host)
    view = _project(raw)
    assert view["_unclassified"] == []
    assert view["divinations_total"] == view["divinations_left"] == raw["divinations_total"]
    fogged = sum(c["hidden"] for c in view["cells"])
    assert {a["args"]["tool"] for a in view["legal_actions"]} == {"big", "small"}
    assert len(view["legal_actions"]) == 2 * fogged


# ── The reward screen and the potion belt (GH #1282) ────────────────────────

# Potions whose popup offers Use outside combat (PotionUsage.AnyTime).
ANY_TIME_POTIONS = {"FRUIT_JUICE", "BLOOD_POTION", "ENTROPIC_BREW", "FOUL_POTION"}
# A run whose path offers both a potion reward and a chest under KEY. Content
# differs between game builds, so each build has its own.
REWARD_LABELS = {
    "v0.107.1": "REWARD6",
    "v0.111.0": "REWARD0",
    "v0.113.0": "REWARD1",
    "v0.114.0": "REWARD1",
    "v0.115.0": "REWARD1",
}
REWARD_LABEL = REWARD_LABELS.get(sts2_client.GAME_VERSION, "REWARD6")


def _next_screen_action(state: dict, rnd) -> dict:
    """Plays on through everything but the reward screen, never touching a potion."""
    if state["decision"] == "combat_play":
        return referee_spike.choose(state, rnd)
    if state["decision"] == "map_select":
        # A chest is a sure relic reward.
        chest = [c for c in state["choices"] if c["type"] == "Treasure"]
        if chest:
            return {
                "cmd": "action",
                "action": "select_map_node",
                "args": {"col": chest[0]["col"], "row": chest[0]["row"]},
            }
    legal = [a for a in state["legal_actions"] if "potion" not in a["action"]]
    pick = rnd.choice(legal)
    cmd = {"cmd": "action", "action": pick["action"]}
    if "choose" in pick:
        cmd["args"] = {"indices": str(pick["choose"]["from"][0])}
    elif "args" in pick:
        cmd["args"] = pick["args"]
    return cmd


def _held(state: dict) -> tuple[list[str], list[str]]:
    player = state["player"]
    return [r["id"] for r in player["relics"]], [p["entry"] for p in player.get("potions", [])]


def test_relic_and_potion_rewards_can_be_skipped_and_the_run_goes_on():
    skipped, stats = _skip_a_relic_and_a_potion(REWARD_LABEL)
    assert set(skipped) == {"relic", "potion"}, skipped
    assert stats["unclassified_fields"] == []


def _skip_a_relic_and_a_potion(label: str) -> tuple[dict[str, str], dict]:
    skipped: dict[str, str] = {}
    with Host(referee=True) as host:
        state = _referee_run(host, label)
        rnd = referee_spike.random.Random(label)
        opened = None  # the card reward taken last; skipped, it stays (GH #2089)
        for _ in range(3000):
            if state["decision"] == "game_over" or len(skipped) == 2:
                break
            if state["decision"] != "rewards":
                if state["decision"] != "card_reward":
                    opened = None
                state = host.send(**_next_screen_action(state, rnd))
                continue
            if opened is not None and any(r["index"] == opened for r in state["rewards"]):
                state = host.send(cmd="action", action="skip_reward", args={"reward_index": opened})
                opened = None
                continue
            opened = None
            listed = {a["action"] for a in state["legal_actions"]}
            assert {"take_reward", "skip_reward", "proceed"} <= listed
            target = next(
                (
                    r
                    for r in state["rewards"]
                    if r["type"] in ("relic", "potion") and r["type"] not in skipped
                ),
                None,
            )
            if target is None:
                pick = state["rewards"][0]
                if pick["type"] == "card":
                    opened = pick["index"]
                state = host.send(
                    cmd="action", action="take_reward", args={"reward_index": pick["index"]}
                )
                continue
            relics, potions = _held(state)
            after = host.send(
                cmd="action", action="skip_reward", args={"reward_index": target["index"]}
            )
            assert after["type"] == "decision", after
            # Gone from the screen and not given to the player.
            assert all(r["index"] != target["index"] for r in after.get("rewards", []))
            assert _held(after) == (relics, potions)
            skipped[target["type"]] = target["id"]
            # Leave whatever else is on the screen: nothing more is taken.
            gold = after["player"]["gold"]
            if after["decision"] == "rewards":
                after = host.send(cmd="action", action="proceed")
            assert after["type"] == "decision" and after["decision"] != "rewards"
            assert _held(after) == (relics, potions) and after["player"]["gold"] == gold
            state = after
        stats = host.send(cmd="referee_stats")
    return skipped, stats


def test_the_potion_belt_is_usable_outside_combat_where_the_game_allows_it():
    # A referee run collects potions off the reward screens; on the map every
    # held potion can be discarded, and only an AnyTime potion drunk.
    with Host(referee=True) as host:
        state = _referee_run(host, "BELT1")
        rnd = referee_spike.random.Random("BELT1")
        for _ in range(3000):
            if state["decision"] == "map_select" and state["player"].get("potions"):
                break
            if state["decision"] == "rewards":
                pick = state["rewards"][0]
                state = host.send(
                    cmd="action", action="take_reward", args={"reward_index": pick["index"]}
                )
            else:
                state = host.send(**_next_screen_action(state, rnd))
        assert state["decision"] == "map_select", state["decision"]
        held = state["player"]["potions"]
        listed = state["legal_actions"]
        for potion in held:
            slot = {"potion_index": potion["index"]}
            assert {"action": "discard_potion", "args": slot} in listed
            drinkable = {"action": "use_potion", "args": slot} in listed
            assert drinkable == (potion["entry"] in ANY_TIME_POTIONS), potion
        first = held[0]
        after = host.send(
            cmd="action", action="discard_potion", args={"potion_index": first["index"]}
        )
    assert after["decision"] == "map_select"
    assert len(after["player"]["potions"]) == len(held) - 1


def test_a_potion_is_drunk_and_discarded_on_the_map_screen():
    # The default host can hand out an AnyTime potion; the game rule itself is
    # checked through the referee view of the same screen.
    with Host(referee=False) as host:
        state = host.send(cmd="start_run", character="Ironclad", seed="BELT2", ascension=0)
        rnd = referee_spike.random.Random("BELT2")
        for _ in range(40):
            if state.get("decision") == "map_select":
                break
            state = host.send(**referee_spike.choose(state, rnd))
        assert state["decision"] == "map_select"
        host.send(cmd="set_player", potions=["FRUIT_JUICE", "STRENGTH_POTION"])
        max_hp = state["player"]["max_hp"]

        drunk = host.send(cmd="action", action="use_potion", args={"potion_index": 0})
        assert drunk["decision"] == "map_select"
        assert drunk["player"]["max_hp"] == max_hp + 5  # Fruit Juice
        assert [p["entry"] for p in drunk["player"]["potions"]] == ["STRENGTH_POTION"]

        slot = drunk["player"]["potions"][0]["index"]
        dropped = host.send(cmd="action", action="discard_potion", args={"potion_index": slot})
        assert dropped["decision"] == "map_select"
        assert dropped["player"]["potions"] == []
        assert dropped["player"]["max_hp"] == max_hp + 5


def test_the_reward_screen_lists_each_reward_with_take_and_skip():
    payload = {
        "type": "decision",
        "decision": "rewards",
        "rewards": [
            {"index": 0, "type": "gold", "amount": 15},
            {"index": 2, "type": "relic", "id": "ANCHOR", "name": "Anchor", "description": "x"},
        ],
        "__potion_belt": {
            "type": "ok",
            "slots": [
                {"potion_index": 0, "usable": True, "discardable": True},
                {"potion_index": 1, "usable": False, "discardable": True},
            ],
        },
    }
    view = _project(payload)
    assert view["_unclassified"] == []
    assert "__potion_belt" not in view
    assert view["legal_actions"] == [
        {"action": "take_reward", "args": {"reward_index": 0}},
        {"action": "take_reward", "args": {"reward_index": 2}},
        {"action": "skip_reward", "args": {"reward_index": 0}},
        {"action": "skip_reward", "args": {"reward_index": 2}},
        {"action": "proceed"},
        {"action": "use_potion", "args": {"potion_index": 0}},
        {"action": "discard_potion", "args": {"potion_index": 0}},
        {"action": "discard_potion", "args": {"potion_index": 1}},
    ]


def test_a_skipped_card_reward_stays_on_the_reward_screen():
    # GH #2089: the card screen's Skip is EndSelectionAndDoNotCompleteReward,
    # so the game re-enables the reward's button (NRewardButton.GetReward).
    # Open it, skip, take the gold, reopen it: the same cards, still pickable.
    label = "SKIPCARD1"
    with Host(referee=True) as host:
        state = _referee_run(host, label)
        rnd = referee_spike.random.Random(label)
        for _ in range(400):
            if state.get("decision") == "rewards":
                break
            state = host.send(**_next_screen_action(state, rnd))
        assert state["decision"] == "rewards", state.get("decision")
        card = next(r for r in state["rewards"] if r["type"] == "card")
        gold = next(r for r in state["rewards"] if r["type"] == "gold")
        listed = [r["index"] for r in state["rewards"]]
        deck = state["player"]["deck_size"]

        opened = host.send(cmd="action", action="take_reward", args={"reward_index": card["index"]})
        assert opened["decision"] == "card_reward"
        offered = [c["id"] for c in opened["cards"]]

        back = host.send(cmd="action", action="skip_card_reward")
        assert back["decision"] == "rewards", back.get("decision")
        assert [r["index"] for r in back["rewards"]] == listed
        assert {"action": "take_reward", "args": {"reward_index": card["index"]}} in back[
            "legal_actions"
        ]

        paid = host.send(cmd="action", action="take_reward", args={"reward_index": gold["index"]})
        assert paid["decision"] == "rewards"
        assert [r["index"] for r in paid["rewards"]] == [card["index"]]
        assert paid["player"]["gold"] == back["player"]["gold"] + gold["amount"]

        reopened = host.send(
            cmd="action", action="take_reward", args={"reward_index": card["index"]}
        )
        assert reopened["decision"] == "card_reward"
        assert [c["id"] for c in reopened["cards"]] == offered
        picked = host.send(cmd="action", action="select_card_reward", args={"card_index": 0})
        assert picked["type"] == "decision" and picked["decision"] != "rewards"
        assert picked["player"]["deck_size"] == deck + 1


def test_a_default_host_still_takes_the_rewards_itself():
    with Host(referee=False) as host:
        state = host.send(cmd="start_run", character="Ironclad", seed="REWARD2", ascension=0)
        rnd = referee_spike.random.Random("REWARD2")
        seen = set()
        for _ in range(400):
            seen.add(state.get("decision"))
            if state.get("decision") == "game_over" or state.get("floor", 0) >= 4:
                break
            state = host.send(**referee_spike.choose(state, rnd))
    assert "card_reward" in seen and "rewards" not in seen


# ── Fail closed on a swallowed error (GH #1283) ─────────────────────────────

# The empty catch around ProceedFromTerminalRewardsScreen in ForceToMap, which
# every combat on the way to the map passes. STS2_HOST_FAULT_INJECT makes its
# try block throw, as a missing Godot node would.
FORCED_SITE = "ForceToMap"


def test_a_swallowed_error_ends_a_referee_episode(monkeypatch):
    monkeypatch.setenv("STS2_HOST_FAULT_INJECT", FORCED_SITE)
    # A0: the run must win its first fight to reach the map at all.
    run = referee_spike.play(character="Ironclad", ascension=0, label="FAULT0", key_hex=KEY)
    # Void, not lost: the run stops at the first swallow with referee_fault.
    assert "error" not in run, run
    assert run.get("fault", "").startswith("host fault: catch:ForceToMap:"), run
    assert "injected fault" in run["fault"]
    assert "victory" not in run


def test_a_scoring_worker_does_not_say_where_the_host_failed(monkeypatch):
    monkeypatch.setenv("STS2_HOST_FAULT_INJECT", FORCED_SITE)
    with Host(referee=True, diag=False) as host:
        state = _referee_run(host, "FAULT1")
        rnd = referee_spike.random.Random("FAULT1")
        for _ in range(400):
            if state.get("type") != "decision":
                break
            state = host.send(**referee_spike.choose_legal(state, rnd))
    assert state == {"type": "referee_fault", "message": "host fault"}


def test_a_default_host_only_counts_swallowed_errors(monkeypatch):
    monkeypatch.setenv("STS2_HOST_FAULT_INJECT", FORCED_SITE)
    run = referee_spike.play(
        character="Ironclad", ascension=0, label="FAULT2", key_hex=None, census=True
    )
    assert "fault" not in run and "error" not in run, run
    sites = run["host_faults"]
    assert [s for s in sites if s.startswith("catch:ForceToMap:")], sites
    assert run["floor"] > 1


def test_the_cosmetic_generator_depends_on_the_key_alone():
    # Rng.Chaotic is wall-clock seeded and drawn on frame timers (VFX). Keyed
    # as a counted stream it broke 14 of 150 transcript replays through
    # Trial's entrant number (#1636). Two hosts started in different seconds,
    # one of them after extra draws, must draw the same values.
    def draws(key: str, warmup: int) -> list[int]:
        with Host(referee=True) as host:
            host.send(cmd="start_run", character="Ironclad", seed="CH1", ascension=0, rng_key=key)
            if warmup:
                host.send(cmd="referee_chaotic", count=warmup)
            return host.send(cmd="referee_chaotic", count=3)["draws"]

    first = draws(KEY, 0)
    time.sleep(1.1)
    assert draws(KEY, 5) == first
    assert len(set(first)) == 1
    assert draws(OTHER_KEY, 0) != first


def test_an_enemy_keeps_its_combat_id_when_another_dies():
    """GH #1651: `index` shifts after a death, `combat_id` stays with the creature."""
    shifted = 0
    with Host(referee=True) as host:
        state = host.send(
            cmd="start_run", character="Ironclad", seed="CID1", ascension=0, rng_key=KEY
        )
        rnd = referee_spike.random.Random("CID1")
        seen: dict[int, tuple[int, str]] = {}
        for _ in range(400):
            if state.get("type") != "decision" or state.get("decision") == "game_over":
                break
            if state.get("decision") == "map_select":
                seen = {}
            if state.get("decision") == "combat_play":
                enemies = state["enemies"]
                ids = [e["combat_id"] for e in enemies]
                assert len(set(ids)) == len(ids), ids
                for e in enemies:
                    was = seen.get(e["combat_id"])
                    if was is not None:
                        assert was[1] == e["id"], "a combat_id names one creature"
                        shifted += was[0] != e["index"]
                    seen[e["combat_id"]] = (e["index"], e["id"])
            state = host.send(**referee_spike.choose(state, rnd))
    assert shifted > 0, "no death moved an enemy; pick another seed"


def test_a_relic_shows_its_icon_status(game):
    # GH #1882: Venerable Tea Set's icon pulses (RelicStatus.Active) while its
    # +2 Energy is pending after a rest site, and has no counter, so only the
    # status tells a player the charge is there.
    state = game.start(character="Ironclad", seed="TEASTATUS")
    game.skip_neow(state)
    r = game.set_player(relics=["VENERABLE_TEA_SET"])
    assert r.get("type") != "error", r
    tea = [x for x in r["player"]["relics"] if x["id"] == "VENERABLE_TEA_SET"]
    assert tea, r["player"]["relics"]
    assert tea[0]["status"] == "normal"
    view = game.enter_room("rest_site")
    tea = [x for x in view["player"]["relics"] if x["id"] == "VENERABLE_TEA_SET"]
    assert tea[0]["status"] == "active", tea
    projected = _project(view)
    assert projected["_unclassified"] == []
    shown = [x for x in projected["player"]["relics"] if x["id"] == "VENERABLE_TEA_SET"]
    assert shown[0]["status"] == "active"


def test_a_fight_names_its_encounter(game):
    # PROTOCOL question 8: the encounter id is sent as a derived value; each
    # starting roster belongs to one encounter, so it says nothing the
    # screen does not.
    state = game.start(character="Ironclad", seed="ENCOUNTERID")
    game.skip_neow(state)
    r = game.set_player(hp=70, max_hp=80, deck=["STRIKE_IRONCLAD"] * 10, relics=[], potions=[])
    assert r.get("type") != "error", r
    view = game.enter_room("combat", encounter="SHRINKER_BEETLE_WEAK")
    assert view.get("encounter_id") == "SHRINKER_BEETLE_WEAK", view.get("encounter_id")
    projected = _project(view)
    assert projected["_unclassified"] == []
    assert projected.get("encounter_id") == "SHRINKER_BEETLE_WEAK"
