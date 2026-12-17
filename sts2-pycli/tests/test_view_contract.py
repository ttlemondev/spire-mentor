"""The Spire Bench view contract (``spire-bench/PROTOCOL.md``, "The view contract").

Three promises, each with a gate here:

* **No fact only in text.** Every value the game substitutes into a title or
  description is also in the view as data. ``dump_text_vars`` checks every
  card, relic, potion, power and enchantment template; the event sweep
  (``event_coverage``) checks every option of every page it reaches.
* **A schema.** ``spire-bench/view-schema/<build>.json`` is what the host's
  allow-list generates, so a change to the view is a visible diff.
* **A version.** The host, the gateway code and the schema name the same one.
"""

from __future__ import annotations

import json
import os
import random
import subprocess

import event_coverage as ec
import pytest
import referee_spike
import sts2_client
from spire_bench import view_schema
from spire_bench.protocol import VIEW_VERSION
from sts2_client import Game

pytestmark = pytest.mark.oracle


#: An episode key for the keyed hosts here: the referee's payload (its ids,
#: its full numbers, its interactive screens) on a host that takes every command.
KEY = "5b" * 32


def _env(referee: bool, keyed: bool = False) -> dict[str, str]:
    """The environment of a default host, a keyed one, or a referee with diagnostics."""
    env = os.environ.copy()
    for name in ("STS2_REFEREE", "STS2_REFEREE_DIAG", "STS2_KEYED_RNG"):
        env.pop(name, None)
    if referee:
        env["STS2_REFEREE"] = "1"
        env["STS2_REFEREE_DIAG"] = "1"
    if keyed:
        env["STS2_KEYED_RNG"] = "1"
    return env


@pytest.fixture
def keyed_game(monkeypatch):
    monkeypatch.setenv("STS2_KEYED_RNG", "1")
    game = Game()
    yield game
    game.close()


def _host(*lines: dict, referee: bool = False) -> list[dict]:
    """The JSON replies of a fresh host to ``lines`` (the ready line first)."""
    proc = subprocess.run(
        sts2_client.headless_cmd(),
        input="".join(json.dumps(line) + "\n" for line in (*lines, {"cmd": "quit"})),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_env(referee),
        cwd=sts2_client.REPO_ROOT,
        timeout=sts2_client.reply_timeout(),
        check=False,
    )
    return [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]


# ── the schema and the version ──────────────────────────────────────────────


def test_the_checked_in_schema_is_what_the_allow_list_generates():
    path = view_schema.schema_path()
    assert path.exists(), f"no schema for this build: run `just bench-view-schema {path.stem}`"
    assert path.read_text(encoding="utf-8") == view_schema.render(view_schema.generate()), (
        f"the view changed: run `just bench-view-schema {path.stem}`, review the diff, and "
        "move RefereeView.ViewVersion (minor: a field was added; major: anything else)"
    )


def test_every_allowed_field_has_a_type():
    reply = _host({"cmd": "dump_view_schema"})[1]
    assert reply["untyped"] == []
    fields = reply["schema"]["fields"]
    assert fields["choices[].type"] == {"type": "string", "enum": "MapPointType"}
    assert fields["enemies[].intents[].damage"] == {"type": "integer", "optional": True}
    # A text variable is a number or flag as it is, or an object naming a model or enum.
    assert fields["options[].title_vars.*"] == {"type": ["number", "boolean", "object"]}
    assert "Power" in reply["schema"]["enums"]["CardType"]
    assert "draw_pile[].index" in reply["schema"]["hidden"]
    assert "hand" in reply["schema"]["decisions"]["combat_play"]["always"]


def _schema_parents() -> dict[str, set[str]]:
    schema = json.loads(view_schema.schema_path().read_text(encoding="utf-8"))
    assert not set(schema["hidden"]) & set(schema["fields"]), "a hidden path is listed as a field"
    parents: dict[str, set[str]] = {}
    for path in schema["fields"]:
        parent, _, leaf = path.rpartition(".")
        parents.setdefault(parent, set()).add(leaf)
    return parents


def test_a_localized_title_has_its_id_beside_it_wherever_the_view_sends_it():
    """The id must pass the allow-list on every path the title does: a keyed
    host's payload having it says nothing of the referee's."""
    twins = {
        "enchantment": "enchantment_id",
        "affliction": "affliction_id",
        "event_name": "event_id",
        "act_name": "act_id",
    }
    missing = [
        f"{parent}.{twin}"
        for parent, leaves in _schema_parents().items()
        for name, twin in twins.items()
        if name in leaves and twin not in leaves
    ]
    assert not missing, missing


def test_a_named_thing_has_an_id():
    """`name` is localized text. Osty is the one exception: `osty` is one model."""
    ids = {"id", "entry", "option_id", "character", "type", "kind"}
    bare = [p for p, leaves in _schema_parents().items() if "name" in leaves and not leaves & ids]
    assert bare == ["osty"], bare


def test_the_host_the_gateway_and_the_schema_name_one_view_version():
    ready = _host(referee=True)[0]
    assert ready["view_version"] == VIEW_VERSION
    schema = json.loads(view_schema.schema_path().read_text(encoding="utf-8"))
    assert schema["view_version"] == VIEW_VERSION
    assert schema["game_version"] == sts2_client.GAME_VERSION


# ── no fact only in text: the models ────────────────────────────────────────


def test_every_variable_a_model_text_reads_is_in_the_view_as_data(game: Game):
    game.start(seed="textvars", character="Ironclad")
    reply = game.send({"cmd": "dump_text_vars"})
    assert reply["texts"] > 1500, "the walk over ModelDb looks too short"
    assert reply["missing"] == [], (
        "a template reads a variable the view does not carry: add the model variable, or "
        "name the field that carries it in TextVars.Twins"
    )


# ── no fact only in text: event options ─────────────────────────────────────


def _event(game: Game, event: str, **player) -> list[dict]:
    game.start(seed="textvars", character="Ironclad")
    if player:
        game.set_player(**player)
    state = game.enter_room("event", event=event)
    assert state.get("decision") == "event_choice", state
    assert ec.text_only_vars(state) == []
    return state["options"]


def test_an_enum_word_in_an_option_names_its_enum(game: Game):
    """The Future of Potions prints "Rarity" twice with two meanings: the
    potion's in the title, the offered card's in the description."""
    options = _event(game, "THE_FUTURE_OF_POTIONS", potions=["FIRE_POTION"] * 3)
    assert len(options) == 3
    for option in options:
        assert option["title_vars"] == {"Rarity": {"enum": "PotionRarity", "value": "Common"}}
        described = option["description_vars"]
        assert described["Potion"] == {"model": "POTION.FIRE_POTION"}
        assert described["Rarity"]["enum"] == "CardRarity"
        assert described["Type"]["enum"] == "CardType"
        assert described["Type"]["value"] in ("Attack", "Skill")
        # The word in the text and the member in the data agree.
        assert described["Type"]["value"] in option["description"]


def test_a_rolled_relic_in_an_option_is_a_model_id(game: Game):
    """Welcome to Wongo's names its featured relic only in the description."""
    options = _event(game, "WELCOME_TO_WONGOS", gold=999)
    featured = next(o for o in options if o["text_key"].endswith(".FEATURED_ITEM"))
    relic = featured["description_vars"]["RandomRelic"]
    assert set(relic) == {"model"}
    assert relic["model"].startswith("RELIC.")
    assert isinstance(featured["description_vars"]["FeaturedItemCost"], int)


def test_a_quoted_relic_description_is_a_model_id(game: Game):
    """Tea Master quotes each tea's whole description; the data names the tea."""
    options = _event(game, "TEA_MASTER", gold=999)
    by_key = {o["text_key"].rsplit(".", 1)[-1]: o for o in options}
    assert by_key["BONE_TEA"]["description_vars"]["BoneTeaDescription"] == {
        "model": "RELIC.BONE_TEA"
    }
    assert by_key["EMBER_TEA"]["description_vars"]["EmberTeaDescription"] == {
        "model": "RELIC.EMBER_TEA"
    }


def _vulnerable(game: Game, **start) -> dict:
    """Bash an enemy and return the Vulnerable it now has."""
    game.start(seed="textvars", character="Ironclad", **start)
    state = game.enter_room("monster")
    rnd = random.Random(0)
    for _ in range(80):
        if state.get("decision") != "combat_play":
            break
        powers = [p for e in state["enemies"] for p in e.get("powers") or []]
        vulnerable = [p for p in powers if p["id"] == "VULNERABLE_POWER"]
        if vulnerable:
            return vulnerable[0]
        bash = next((c for c in state["hand"] if c["id"] == "CARD.BASH" and c["can_play"]), None)
        state = (
            game.act("play_card", card_index=bash["index"], target_index=0)
            if bash
            else game.send(referee_spike.choose(state, rnd))
        )
    pytest.fail("Bash never applied Vulnerable")


def test_a_number_keeps_its_fraction(keyed_game: Game):
    """Vulnerable's multiplier is 1.5; an int cast sent 1."""
    power = _vulnerable(keyed_game, rng_key=KEY)
    assert power["vars"]["DamageIncrease"] == pytest.approx(1.5)


def test_a_model_is_sent_by_id_next_to_its_name(keyed_game: Game):
    """A localized name is no id: the act, the character, the event, and a
    card's enchantment each have one."""
    game = keyed_game
    state = game.start(seed="textvars", character="Regent", rng_key=KEY)
    assert state["player"]["character"] == "REGENT"
    assert state["context"]["act_id"] in ("OVERGROWTH", "UNDERDOCKS")
    game.set_player(deck=["STRIKE_REGENT"] * 5)
    state = game.enter_room("event", event="SELF_HELP_BOOK")
    assert state["event_id"] == "SELF_HELP_BOOK"
    for _ in range(6):
        if state.get("decision") != "event_choice":
            break
        option = next(o for o in state["options"] if not o.get("is_locked"))
        state = game.act("choose_option", option_index=option["index"])
        if state.get("decision") == "card_select":
            state = game.act("select_cards", indices="0")
    enchanted = [c for c in state["player"]["deck"] if c.get("enchantment")]
    assert enchanted, "Self-Help Book enchanted no card"
    assert enchanted[0]["enchantment_id"] in ("SHARP", "NIMBLE", "SWIFT")


def test_the_default_payload_has_none_of_the_referee_only_fields(game: Game):
    state = game.start(seed="textvars", character="Regent")
    assert "character" not in state["player"]
    assert "act_id" not in state["context"]
    state = game.enter_room("event", event="SELF_HELP_BOOK")
    assert "event_id" not in state


def test_the_default_payload_keeps_its_integers(game: Game):
    """It feeds measured pipelines (parity fixtures, the PPO encoder)."""
    value = _vulnerable(game)["vars"]["DamageIncrease"]
    assert value == 1 and isinstance(value, int)


# ── the whole contract on real observations ─────────────────────────────────


def _projected_run(character: str, seed: str, max_steps: int) -> dict:
    """Plays a run on a keyed host that cannot die, and has a referee host
    project every payload: far more screens than a random referee game sees."""

    def spawn(referee: bool):
        proc = subprocess.Popen(
            sts2_client.headless_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=_env(referee, keyed=not referee),
            cwd=sts2_client.REPO_ROOT,
        )

        def send(cmd: dict | None) -> dict:
            assert proc.stdin is not None and proc.stdout is not None
            if cmd is not None:
                proc.stdin.write(json.dumps(cmd) + "\n")
                proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                assert line, "EOF from game process"
                if line.startswith("{"):
                    return json.loads(line)

        send(None)
        return proc, send

    game_proc, game = spawn(referee=False)
    referee_proc, referee = spawn(referee=True)
    try:
        rnd = random.Random(seed)
        state = game(
            {
                "cmd": "start_run",
                "character": character,
                "seed": seed,
                "ascension": 10,
                "rng_key": KEY,
            }
        )
        decisions: dict[str, int] = {}
        for step in range(max_steps):
            if state.get("type") != "decision" or state.get("decision") == "game_over":
                break
            if step % 5 == 0:
                game({"cmd": "set_player", "hp": 900, "max_hp": 900, "gold": 900})
            view = json.loads(referee({"cmd": "referee_project", "payload": state})["view"])
            decisions[view["decision"]] = decisions.get(view["decision"], 0) + 1
            # Mostly the trivial policy, which survives; on the screens with
            # choices, mostly a random legal action, which reaches more pages.
            cmd = None
            chosen = state["decision"] in ("shop", "event_choice", "rest_site", "card_reward")
            if chosen and rnd.random() < 0.75:
                cmd = referee_spike.choose_legal(view, rnd)
            reply = game(cmd or referee_spike.choose(state, rnd))
            if reply.get("type") == "error":
                reply = game(referee_spike.choose(state, rnd))
            state = reply
        stats = referee({"cmd": "referee_stats"})
        stats["decisions"] = decisions
        return stats
    finally:
        game_proc.kill()
        referee_proc.kill()
        game_proc.wait()
        referee_proc.wait()


def _assert_contract_held(stats: dict) -> None:
    assert stats["unclassified_fields"] == []
    assert stats["mistyped_fields"] == [], "a field's JSON kind is not the schema's"
    # A projected payload has no map: the referee attaches it to its own replies.
    missing = [m for m in stats["missing_fields"] if not m.endswith(": map")]
    assert missing == [], "a field the schema calls always-present was absent"
    assert stats["text_only_vars"] == []


def _project(states: list[dict]) -> tuple[list[dict], dict]:
    """A referee host's view of each payload, and its checks over all of them."""
    replies = _host(
        *({"cmd": "referee_project", "payload": state} for state in states),
        {"cmd": "referee_stats"},
        referee=True,
    )
    views = [json.loads(reply["view"]) for reply in replies[1 : 1 + len(states)]]
    return views, replies[1 + len(states)]


def test_the_crystal_sphere_keeps_the_contract(keyed_game: Game):
    """No random game reaches it often enough to rely on."""
    game = keyed_game
    game.start(seed="SPHERE1", rng_key=KEY)
    state = game.enter_room("event", event="CRYSTAL_SPHERE")
    assert state["event_id"] == "CRYSTAL_SPHERE"
    state = game.act("choose_option", option_index=state["options"][0]["index"])
    states = []
    while state.get("decision") == "crystal_sphere" and len(states) < 12:
        states.append(state)
        state = game.send(referee_spike.choose(state, random.Random(0)))
    assert len(states) >= 2, "the sphere took no click"
    views, stats = _project(states)
    assert all(view["decision"] == "crystal_sphere" for view in views)
    cells = [cell for view in views for cell in view["cells"]]
    assert any(cell["hidden"] for cell in cells)
    assert any("item" in cell for cell in cells), "no click uncovered an item"
    _assert_contract_held(stats)


def test_a_potion_swap_keeps_the_contract(keyed_game: Game):
    """A potion reward that finds a full belt (GH #1069)."""
    game = keyed_game
    state = game.start(seed="SWAPW", rng_key=KEY)
    game.skip_neow(state)
    game.set_player(potions=["FIRE_POTION", "BLOCK_POTION", "ENERGY_POTION"])
    state = game.enter_room("event", event="WELLSPRING")
    bottle = next(o["index"] for o in state["options"] if o.get("title") == "Bottle")
    state = game.act("choose_option", option_index=bottle)
    # The keyed host shows the reward screen, as the referee does.
    assert state["decision"] == "rewards"
    (rewards,), _ = _project([state])
    take = next(a for a in rewards["legal_actions"] if a["action"] == "take_reward")
    state = game.act("take_reward", **take.get("args", {}))
    assert state["decision"] == "potion_swap"
    (view,), stats = _project([state])
    # Declining names no slot: the view leaves an absent value out.
    assert [o.get("discard_slot") for o in view["options"]] == [None, 0, 1, 2]
    assert "discard_slot" not in view["options"][0]
    _assert_contract_held(stats)


@pytest.mark.parametrize("character", ["Regent"])
def test_a_short_run_keeps_the_contract(character: str):
    stats = _projected_run(character, "VC1", max_steps=250)
    assert stats["decisions"].get("combat_play", 0) > 50, stats["decisions"]
    _assert_contract_held(stats)


@pytest.mark.slow
@pytest.mark.parametrize("character", referee_spike.CHARACTERS)
def test_two_acts_keep_the_contract(character: str):
    stats = _projected_run(character, "VC2", max_steps=4000)
    assert len(stats["decisions"]) >= 6, stats["decisions"]
    _assert_contract_held(stats)


#: One pre-state's sweep of the whole roster took 550 s on its own, against
#: the suite's 600 s timeout, and timed out beside other tests (GH #2165).
#: Each event is swept on its own, so the roster splits freely. The sweep
#: starts a game host for every path it walks and none of them is cached
#: (`event_coverage._drive` watches the host's stderr), so a shard's time
#: follows the machine's speed and load.
_EVENT_SHARDS = 8

#: A shard's limit, in place of the suite's 600 s. Measured on a slow machine
#: only (2026-12-12: a laptop whose cores ran at 0.4 to 0.8 GHz beside a
#: training lane, about 7x the time above): on eight workers there a quarter
#: of the roster ran past 600 s, and an eighth took 324 to 780 s. A shard that
#: nears this limit on a healthy machine is a host that hangs or a sweep that
#: grew, not a reason to raise it.
_EVENT_SHARD_TIMEOUT_S = 1800


@pytest.mark.slow
@pytest.mark.timeout(_EVENT_SHARD_TIMEOUT_S)
@pytest.mark.parametrize("shard", range(_EVENT_SHARDS))
@pytest.mark.parametrize("prestate", ["base", "full_potions"])
def test_no_event_option_holds_a_fact_only_in_text(prestate: str, shard: int):
    """Every option of every event page the sweep reaches (an eighth of the roster per shard)."""
    events = [e["id"] for e in ec.roster()][shard::_EVENT_SHARDS]
    assert events, "the roster is empty"
    results = ec.sweep_all(events, prestates=[prestate], seed="cov1", character="Ironclad")
    text_only = sorted({site for r in results for site in r.text_only_vars})
    assert text_only == [], (
        "the game put a value into an option's text that the host could not send as data: "
        "teach TextVars to resolve it, or list it in TextVars.FreeText if it holds no game fact"
    )
