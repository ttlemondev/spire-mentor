"""Spire Bench: an author registers an agent with an invite and sends its
entry, through the gateway (GH #2192)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from spire_bench import author, entries, fidelity, registry, site
from spire_bench import gateway as gateway_module
from spire_bench.client import BenchError, SpireBench
from spire_bench.registry import Registry, RegistryError
from test_spire_bench_gateway import TOKENS, gateway
from test_spire_bench_site import COMMITMENT, _card

PROFILE = {
    "name": "Instinct <d2500>",
    "author": "The operators",
    "url": "https://example.org/instinct",
    "kind": "adapter",
    "about": "One net & no search.",
}


def _refused(status: int, said: str, call: Any, *args: Any) -> None:
    with pytest.raises((BenchError, RegistryError)) as exc:
        call(*args)
    assert exc.value.status == status, exc.value
    assert said in str(exc.value), exc.value


# ── the registry ─────────────────────────────────────────────────────────────
def test_an_invite_registers_an_agent_and_its_token_names_it(tmp_path):
    reg = Registry(tmp_path / "registry.jsonl")
    invite = reg.mint_invite("alice")
    token = reg.register(invite, "my-agent")
    assert reg.agent_for(token) == "my-agent"
    assert reg.agent_for("sbt_wrong") is None and reg.agent_for("") is None
    # The log holds neither secret, and a new reader of it knows the agent.
    log = (tmp_path / "registry.jsonl").read_text(encoding="utf-8")
    assert token not in log and invite not in log
    again = Registry(tmp_path / "registry.jsonl")
    assert again.agent_for(token) == "my-agent"
    assert again.agents["my-agent"]["account"] == "alice"


def test_an_invite_is_for_as_many_agents_as_the_operator_said(tmp_path):
    reg = Registry(tmp_path / "registry.jsonl")
    one, two = reg.mint_invite("alice"), reg.mint_invite("bob", agents=2)
    reg.register(one, "alice-1")
    _refused(403, "this invite is for 1 agent(s)", reg.register, one, "alice-2")
    reg.register(two, "bob-1")
    reg.register(two, "bob-2")
    _refused(403, "this invite is for 2 agent(s)", reg.register, two, "bob-3")
    _refused(403, "unknown invite", reg.register, "sbi_guess", "carol")
    _refused(400, "at least one agent", reg.mint_invite, "carol", 0)
    # An account is a label: the registry holds no address.
    _refused(400, "not an address", reg.mint_invite, "carol@example.org")
    _refused(400, "not an address", reg.mint_invite, "carol\n")


@pytest.mark.parametrize(
    "bad", ["a", "A-team", "-ab", "ab-", "a b", "a/b", "../x", "x" * 33, "", "ab\n", "ab\r\n"]
)
def test_an_agent_id_that_could_not_name_an_episode_is_refused(tmp_path, bad):
    reg = Registry(tmp_path / "registry.jsonl")
    _refused(400, "an agent id is 2 to 32", reg.register, reg.mint_invite("alice"), bad)


def test_an_agent_id_is_taken_for_good(tmp_path):
    reg = Registry(tmp_path / "registry.jsonl", reserved=["Alpha"])
    invite = reg.mint_invite("alice", agents=5)
    token = reg.register(invite, "my-agent")
    _refused(409, "is taken", reg.register, invite, "my-agent")
    # The operator's own agents, whatever their case.
    _refused(409, "is taken", reg.register, invite, "alpha")
    # A revoked agent loses its token and keeps its id: nobody plays its
    # episodes a second time.
    reg.revoke("my-agent")
    assert reg.agent_for(token) is None
    _refused(409, "is taken", reg.register, invite, "my-agent")
    _refused(404, "no registered agent", reg.revoke, "nobody")


def test_a_new_token_replaces_the_old_one(tmp_path):
    reg = Registry(tmp_path / "registry.jsonl")
    old = reg.register(reg.mint_invite("alice"), "my-agent")
    new = reg.new_token("my-agent")
    assert reg.agent_for(old) is None and reg.agent_for(new) == "my-agent"
    # Also the way back for a revoked agent.
    reg.revoke("my-agent")
    back = reg.new_token("my-agent")
    assert reg.agent_for(new) is None and reg.agent_for(back) == "my-agent"
    assert Registry(tmp_path / "registry.jsonl").agent_for(back) == "my-agent"


def test_the_gateways_registry_sees_what_the_operators_command_wrote(tmp_path, monkeypatch, capsys):
    config = tmp_path / "bench.json"
    state = tmp_path / "state"
    config.write_text(
        json.dumps({"state_dir": str(state), "agents": {"tok": "alpha"}}), encoding="utf-8"
    )
    serving = Registry(state / registry.FILE)

    def command(*argv: str) -> str:
        monkeypatch.setattr(sys, "argv", ["bench-registry", str(config), *argv])
        assert registry.main() == 0
        return capsys.readouterr().out.strip()

    invite = command("invite", "alice")
    serving.refresh()
    token = serving.register(invite, "my-agent")
    new = command("token", "my-agent")
    serving.refresh()
    assert serving.agent_for(token) is None and serving.agent_for(new) == "my-agent"
    assert command("revoke", "my-agent") == "my-agent: revoked"
    serving.refresh()
    assert serving.agent_for(new) is None
    listed = command("list")
    assert "invite  alice: 1 of 1 agent(s)" in listed
    assert "agent   my-agent (alice): revoked" in listed
    # The operator's own agent ids are reserved for the command too.
    assert Registry(state / registry.FILE, ["alpha"]).reserved == {"alpha"}


# ── the entry store ──────────────────────────────────────────────────────────
def test_an_authors_entry_is_held_to_the_checks_of_the_operators_file(tmp_path):
    store = entries.EntryStore(tmp_path / "entries", budget=0.05)
    assert store.get("my-agent") is None and store.all() == {}
    card = _card(tmp_path)
    ref = {"character": "Regent", "ascension": 10}
    with pytest.raises(entries.EntryError, match="send the entry's profile first"):
        store.put_card("my-agent", ref, card)
    with pytest.raises(entries.EntryError, match="kind must be one of"):
        store.put_profile("my-agent", {**PROFILE, "kind": "hybrid"})
    with pytest.raises(entries.EntryError, match="url must be an http"):
        store.put_profile("my-agent", {**PROFILE, "url": "javascript:alert(1)"})
    # A text is stored trimmed, so a link cannot end in a line break.
    assert entries.check_profile("a", {**PROFILE, "url": "https://example.org/a\n"})["url"] == (
        "https://example.org/a"
    )
    with pytest.raises(entries.EntryError, match="at most 600 characters"):
        store.put_profile("my-agent", {**PROFILE, "about": "x" * 601})
    assert store.get("my-agent") is None

    store.put_profile("my-agent", PROFILE)
    entry = store.put_card("my-agent", ref, card)
    assert [(c["character"], c["ascension"], c["game_mode"]) for c in entry["cards"]] == [
        ("Regent", 10, "standard")
    ]
    tampered = json.loads(json.dumps(card))
    tampered["through_view"]["gap_points"] = 0.0
    with pytest.raises(entries.EntryError, match="the gap"):
        store.put_card("my-agent", ref, tampered)
    for bad, said in [
        ({"character": "Watcher", "ascension": 10}, "a card names one of"),
        ({"character": "Regent", "ascension": 11}, "ascension is 0 to 10"),
        ({"character": "Regent", "ascension": "10"}, "a whole number"),
        ({"character": "Regent", "ascension": 5, "game_mode": "dread"}, "a dread run"),
        ({"character": "Regent", "ascension": 10, "game_mode": "blitz"}, "game_mode is one of"),
    ]:
        with pytest.raises(entries.EntryError, match=said):
            store.put_card("my-agent", bad, card)
    strict = entries.EntryStore(tmp_path / "entries", budget=0.01)
    with pytest.raises(entries.EntryError, match=r"the season commits to 0\.01"):
        strict.put_card("my-agent", ref, card)
    assert store.get("my-agent") == entry


def test_a_card_with_counts_that_do_not_add_up_is_refused_before_the_exact_test(
    tmp_path, monkeypatch
):
    # The exact test costs time with its counts (21 s at 20,000 differing
    # seeds before it summed its terms in place), and the gateway checks what
    # any registered agent sends: it runs only on counts that add up.
    store = entries.EntryStore(tmp_path / "entries", budget=0.05)
    store.put_profile("my-agent", PROFILE)
    ref = {"character": "Regent", "ascension": 10}
    card = _card(tmp_path)

    def never(only_view: int, only_native: int) -> float:
        raise AssertionError(f"the exact test ran on {only_view} and {only_native}")

    monkeypatch.setattr(fidelity, "mcnemar_exact", never)
    for change, said in [
        ({"seeds": fidelity.MAX_SEEDS + 1}, "a card holds at most 100000"),
        ({"only_through_view": 10**6, "only_native": 10**6}, "more than the pairs hold"),
        ({"only_native": 10**400}, "not a card this script wrote .OverflowError"),
    ]:
        sent = json.loads(json.dumps(card))
        sent["seeds"] = change.pop("seeds", sent["seeds"])
        sent["through_view"].update(change)
        with pytest.raises(entries.EntryError, match=said):
            store.put_card("my-agent", ref, sent)
    assert store.get("my-agent")["cards"] == []


def test_a_card_replaces_the_one_for_the_same_run_and_a_new_profile_keeps_the_cards(tmp_path):
    store = entries.EntryStore(tmp_path / "entries", budget=0.05)
    store.put_profile("my-agent", PROFILE)
    first, second = _card(tmp_path), _card(tmp_path, failures=1)
    store.put_card("my-agent", {"character": "Regent", "ascension": 10}, first)
    store.put_card("my-agent", {"character": "Ironclad", "ascension": 0}, first)
    entry = store.put_card("my-agent", {"character": "Regent", "ascension": 10}, second)
    assert [(c["character"], c["card"] == second) for c in entry["cards"]] == [
        ("Ironclad", False),
        ("Regent", True),
    ]
    entry = store.put_profile("my-agent", {**PROFILE, "about": "Two nets."})
    assert entry["about"] == "Two nets." and len(entry["cards"]) == 2
    # The mark can change, but not away from under its cards.
    with pytest.raises(entries.EntryError, match="this entry has fidelity cards"):
        store.put_profile("my-agent", {**PROFILE, "kind": "direct"})
    assert store.all() == {"my-agent": entry}
    with pytest.raises(entries.EntryError, match="cannot name a file"):
        store.put_profile("../../etc/passwd", PROFILE)


# ── over HTTP ────────────────────────────────────────────────────────────────
@pytest.fixture
def no_host(monkeypatch):
    """A gateway nobody starts an episode on needs no host: only its hash."""
    monkeypatch.setattr(gateway_module, "engine_hash", lambda version=None: "ab" * 32)


def _invite(config: gateway_module.Config, account: str = "alice", agents: int = 1) -> str:
    """What `just bench-invite` does, beside the running gateway."""
    return Registry(config.state_dir / registry.FILE).mint_invite(account, agents)


def test_an_author_registers_over_http_and_the_token_is_the_agents(tmp_path, no_host):
    with gateway(tmp_path, registration=True) as (url, config):
        assert SpireBench(url, "").info()["registration"] is True
        invite = _invite(config)
        bench = SpireBench(url, "")
        token = bench.register(invite, "my-agent")
        assert token.startswith("sbt_") and bench.token == token
        assert bench.entry() is None
        # The token is the agent's: its episodes are its own, like any agent's.
        _refused(404, "unknown episode", bench.episode, "SB-alpha-000000")
        _refused(401, "unknown token", SpireBench(url, "sbt_guess").entry)
        _refused(403, "this invite is for 1 agent(s)", SpireBench(url, "").register, invite, "two")
        _refused(403, "unknown invite", SpireBench(url, "").register, "sbi_guess", "three")
        more = _invite(config, "bob", agents=3)
        _refused(409, "is taken", SpireBench(url, "").register, more, "my-agent")
        _refused(409, "is taken", SpireBench(url, "").register, more, "alpha")
        _refused(400, "an agent id is 2 to 32", SpireBench(url, "").register, more, "My Agent")
        # An id that prints like a registered one is not a second agent.
        _refused(400, "an agent id is 2 to 32", SpireBench(url, "").register, more, "my-agent\n")
        # The operator's agents still play.
        assert SpireBench(url, "tok-alpha").entry() is None


def test_an_id_that_has_episodes_is_taken_though_no_agent_holds_it_now(tmp_path, no_host):
    """An operator's agent that left the config keeps its rows: nobody
    registers its id and inherits them."""
    state = tmp_path / "state"
    state.mkdir()
    start = {
        "type": "start",
        "episode_id": "SB-retired-000000",
        "agent_id": "retired",
        "episode_no": 0,
        "character": "Ironclad",
        "ascension": 0,
    }
    end = {"type": "end", "episode_id": "SB-retired-000000", "status": "lost", "reason": "died"}
    (state / "episodes.jsonl").write_text(
        json.dumps(start) + "\n" + json.dumps(end) + "\n", encoding="utf-8"
    )
    with gateway(tmp_path, registration=True) as (url, config):
        invite = _invite(config, agents=2)
        _refused(409, "is taken", SpireBench(url, "").register, invite, "retired")
        SpireBench(url, "").register(invite, "newcomer")


def test_a_registration_whose_reply_was_lost_is_not_sent_again(tmp_path, no_host, monkeypatch):
    """The first request may have registered the agent: a second one would
    be refused as taken, and hide that the token is lost."""
    with gateway(tmp_path, registration=True) as (url, config):
        bench = SpireBench(url, "", retries=3)
        sent = []

        def dropped(method, path, data):
            sent.append(path)
            raise ConnectionResetError("the reply was lost")

        monkeypatch.setattr(bench, "_once", dropped)
        with pytest.raises(ConnectionResetError):
            bench.register(_invite(config), "my-agent")
        assert sent == ["/v0/register"]

        # So it goes out on a fresh connection, like a start: one the server
        # closed while it sat idle would fail a request that registered nothing.
        idle = SpireBench(url, "")
        idle.info()
        kept = idle._conn
        assert kept is not None
        idle._used -= 2 * idle.IDLE_RECONNECT
        idle.register(_invite(config, "bob"), "after-a-pause")
        assert idle._conn is not kept


def test_a_registry_the_gateway_cannot_read_does_not_stop_the_deadlines(tmp_path, no_host, capsys):
    """The reaper reads the registry each tick; a broken line in it must not
    end the task that also enforces every episode's deadlines."""
    import asyncio

    config = gateway_module.Config(
        season_key=bytes(range(32)), agents=dict(TOKENS), state_dir=tmp_path / "state"
    )
    bench = gateway_module.Bench(config)
    log = bench.registry.path
    invite = bench.registry.mint_invite("alice", agents=2)
    token = bench.registry.register(invite, "my-agent")
    good = log.read_text(encoding="utf-8")
    log.write_text(good + "not json\n", encoding="utf-8")
    asyncio.run(bench.reap())
    asyncio.run(bench.reap())
    # It keeps what it last read, says what is wrong once, and writes nothing
    # to a log it cannot read.
    assert bench.agent_for(f"Bearer {token}") == "my-agent"
    assert capsys.readouterr().err.count("line 3 is not a registry row") == 1
    _refused(503, "line 3 is not a registry row", bench.registry.register, invite, "second")
    _refused(503, "line 3 is not a registry row", Registry, log)
    assert log.read_text(encoding="utf-8") == good + "not json\n"
    # Bytes that are no text are the same case: they end no task either.
    log.write_bytes(good.encode() + b"\xff\n")
    asyncio.run(bench.reap())
    assert "line 3 is not a registry row" in capsys.readouterr().err
    assert bench.agent_for(f"Bearer {token}") == "my-agent"
    # The operator fixes the file, and the gateway reads it again.
    log.write_text(good, encoding="utf-8")
    asyncio.run(bench.reap())
    assert bench.registry.register(invite, "second").startswith("sbt_")


def test_a_server_that_does_not_register_says_so(tmp_path, no_host):
    with gateway(tmp_path) as (url, config):
        assert SpireBench(url, "").info()["registration"] is False
        invite = _invite(config)
        _refused(403, "registration is closed", SpireBench(url, "").register, invite, "my-agent")


def test_an_author_sends_the_entry_and_the_site_shows_it(tmp_path, no_host, monkeypatch):
    card = _card(tmp_path)
    with gateway(tmp_path, registration=True, failure_budget=0.05) as (url, config):
        bench = SpireBench(url, "")
        bench.register(_invite(config), "my-agent")
        _refused(400, "kind must be one of", bench.put_entry, {**PROFILE, "kind": "hybrid"})
        _refused(400, "send the entry's profile first", bench.put_card, "Regent", 10, card)
        assert bench.put_entry(PROFILE)["cards"] == []
        entry = bench.put_card("Regent", 10, card)
        assert entry["cards"][0]["card"] == card and bench.entry() == entry
        _refused(400, "a card names one of", bench.put_card, "Watcher", 10, card)
        _refused(413, "at most", bench.put_entry, {**PROFILE, "about": "x" * 300_000})
        # Anyone reads the entries, as anyone reads the scores.
        assert SpireBench(url, "").entries() == {"my-agent": entry}

        shown = site.live_entries(url, 0.05)
        assert shown["my-agent"]["name"] == "Instinct <d2500>"
        with pytest.raises(site.SiteError, match=r"the season commits to 0\.01"):
            site.live_entries(url, 0.01)

        # The author's command line does the same.
        other = SpireBench(url, "")
        other.register(_invite(config, "bob"), "bobs-agent")
        profile = tmp_path / "profile.json"
        profile.write_text(json.dumps({"kind": "direct", "name": "Bob's"}), encoding="utf-8")
        monkeypatch.setenv(author.TOKEN_ENV, other.token)
        monkeypatch.setattr(sys, "argv", ["bench-entry", "entry", url, str(profile)])
        assert author.main() == 0
        assert bench.entries()["bobs-agent"]["name"] == "Bob's"


def test_the_site_command_merges_the_gateways_entries_with_the_operators_file(
    tmp_path, no_host, monkeypatch
):
    commitment = tmp_path / "commitment.json"
    commitment.write_text(json.dumps(COMMITMENT), encoding="utf-8")
    operators = tmp_path / "entries.json"
    operators.write_text(
        json.dumps({"agents": {"alpha": {"kind": "direct", "name": "The operator's alpha"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(site, "season_id", lambda commitment: None)  # a dev server has none
    with gateway(tmp_path, registration=True, failure_budget=0.05) as (url, config):
        bench = SpireBench(url, "")
        bench.register(_invite(config), "my-agent")
        bench.put_entry(PROFILE)
        SpireBench(url, "tok-alpha").put_entry({"kind": "adapter", "name": "What alpha sent"})
        argv = ["bench-site", str(tmp_path / "site"), "--commitment", str(commitment)]
        monkeypatch.setattr(sys, "argv", [*argv, "--gateway", url, "--entries", str(operators)])
        assert site.main() == 0
    board = json.loads((tmp_path / "site" / "s0" / "board.json").read_text(encoding="utf-8"))
    assert board["entries"]["my-agent"]["name"] == "Instinct <d2500>"
    assert board["entries"]["alpha"]["name"] == "The operator's alpha"


def test_a_private_server_shows_nothing_without_a_token(tmp_path, no_host):
    with gateway(tmp_path, registration=True, private=True, read_token="read-me") as (url, config):
        nobody, reader = SpireBench(url, ""), SpireBench(url, "read-me")
        for call in (nobody.info, nobody.scores, nobody.entries):
            _refused(401, "unknown token", call)
        assert reader.info()["registration"] is True
        assert reader.scores() == [] and reader.entries() == {}
        assert SpireBench(url, "tok-alpha").scores() == []
        # The read token reads: it is no agent.
        _refused(401, "unknown token", reader.entry)
        _refused(401, "unknown token", reader.start, "Ironclad", 0)
        # Registering needs the invite, and nothing else.
        registered = SpireBench(url, "")
        registered.register(_invite(config), "my-agent")
        assert registered.scores() == []
        assert site.live_entries(url, token="read-me") == {}


def test_the_operators_tokens_and_the_config_file_keep_working(tmp_path):
    raw = {
        "season_key": "00" * 32,
        "agents": dict(TOKENS),
        "state_dir": str(tmp_path / "state"),
        "registration": True,
        "max_running_per_agent": 2,
        "private": True,
        "read_token": "read-me",
        "failure_budget": 0.05,
    }
    path = tmp_path / "bench.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    config = gateway_module.Config.load(path)
    assert (config.registration, config.max_running_per_agent) == (True, 2)
    assert (config.private, config.read_token, config.failure_budget) == (True, "read-me", 0.05)
    path.write_text(json.dumps({k: raw[k] for k in ("season_key", "agents")}), encoding="utf-8")
    plain = gateway_module.Config.load(path)
    assert (plain.registration, plain.max_running_per_agent, plain.private) == (False, None, False)
    assert plain.read_token is None and plain.failure_budget is None


@pytest.mark.oracle
def test_one_agent_runs_only_so_many_episodes_at_a_time(tmp_path):
    with gateway(tmp_path, max_workers=4, max_running_per_agent=1) as (url, _):
        alpha, beta = SpireBench(url, "tok-alpha"), SpireBench(url, "tok-beta")
        assert alpha.info()["max_running_per_agent"] == 1
        _refused(429, "an agent runs 1 episodes at a time; 1 free", alpha.start, "Ironclad", 0, 2)
        assert len(alpha.start("Ironclad", 0)) == 1
        _refused(429, "an agent runs 1 episodes at a time; 0 free", alpha.start, "Ironclad", 0)
        # The cap is each agent's own.
        assert len(beta.start("Ironclad", 0)) == 1
        assert (
            Path(tmp_path / "state" / "episodes.jsonl")
            .read_text(encoding="utf-8")
            .count('"type": "start"')
            == 2
        )
