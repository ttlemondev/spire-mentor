"""Spire Bench milestone 3: season commit-reveal and the static leaderboard."""

from __future__ import annotations

import hashlib
import io
import json
import random
import sys

import pytest
from spire_bench import season as season_mod
from spire_bench import site as bench_site
from spire_bench.client import SpireBench, VecEnv, random_action
from spire_bench.gateway import Config
from spire_bench.leaderboard import build, judge
from spire_bench.season import (
    SeasonError,
    check_reveal,
    episode_counts,
    fetch_randomness,
    make_commitment,
    make_reveal,
    open_season,
    season_id,
)
from spire_bench.verify import _against_commitment
from test_spire_bench_gateway import TOKENS, gateway

LIMITS = {"decision_deadline": 600.0, "run_deadline": 3600.0, "max_invalid": 20}
RANDOMNESS = hashlib.sha256(b"round").digest()


def _commit() -> tuple[dict, bytes]:
    return make_commitment("s-test", "chain", 1000, "v0.111.0", LIMITS, engine="e" * 64)


# ── game-free ───────────────────────────────────────────────────────────────


def test_the_season_key_needs_the_committed_k_and_depends_on_the_beacon():
    commitment, k = _commit()
    key, sid = open_season(commitment, k, RANDOMNESS)
    assert len(key) == 32 and sid == season_id(commitment)
    other, _ = open_season(commitment, k, hashlib.sha256(b"other round").digest())
    assert other != key
    with pytest.raises(SeasonError, match="does not match"):
        open_season(commitment, bytes(32), RANDOMNESS)
    # Changing anything in the commitment changes the season id.
    assert season_id({**commitment, "limits": {**LIMITS, "max_invalid": 21}}) != sid


def test_a_reveal_with_another_k_does_not_check():
    commitment, k = _commit()
    reveal = make_reveal(commitment, k, RANDOMNESS, {"alpha": 1})
    key, sid, _ = check_reveal(reveal)
    assert (key, sid) == open_season(commitment, k, RANDOMNESS)
    with pytest.raises(SeasonError):
        check_reveal({**reveal, "k": bytes(32).hex()})
    with pytest.raises(SeasonError):
        make_reveal(commitment, bytes(32), RANDOMNESS, {})


def test_drand_randomness_must_be_the_hash_of_the_rounds_signature(monkeypatch):
    sig = bytes(range(48))
    beacon = {"round": 7, "signature": sig.hex(), "randomness": hashlib.sha256(sig).hexdigest()}
    urls = []

    def fake(url: str, timeout: float) -> io.BytesIO:
        urls.append(url)
        return io.BytesIO(json.dumps(beacon).encode())

    monkeypatch.setattr(season_mod.urllib.request, "urlopen", fake)
    assert fetch_randomness("abc", 7) == hashlib.sha256(sig).digest()
    assert urls == [f"{season_mod.DRAND_API}/abc/public/7"]
    beacon["randomness"] = "00" * 32
    with pytest.raises(SeasonError, match="sha256"):
        fetch_randomness("abc", 7)
    beacon["round"] = 8
    with pytest.raises(SeasonError, match="round 8"):
        fetch_randomness("abc", 7)


def _result(agent: str, no: int, *, ok: bool = True, status: str = "won") -> dict:
    out = {"agent_id": agent, "episode_no": no, "character": "Silent", "ascension": 5, "ok": ok}
    return {**out, "status": status} if ok else {**out, "why": "fingerprint differs"}


def test_an_agent_is_scored_only_when_every_episode_is_there_and_verifies():
    rows, flagged = judge(
        [
            _result("alpha", 0),
            _result("alpha", 1, status="lost"),
            _result("alpha", 2, status="void"),
            _result("beta", 0),
            _result("beta", 2),  # episode 1 left out
            _result("gamma", 0),
            _result("gamma", 1, ok=False),
            _result("delta", 0),  # episode 1, the last one, left out
            _result("eps", 0),
            _result("eps", 1),  # beyond the reveal's count
            _result("zeta", 0),  # not in the reveal
            {"ok": False, "why": "no header", "path": "x.jsonl"},
        ],
        {"alpha": 3, "beta": 3, "gamma": 2, "delta": 2, "eps": 1, "eta": 1},
    )
    assert [(r["agent_id"], r["won"], r["finished"], r["void"]) for r in rows] == [
        ("alpha", 1, 2, 1)
    ]
    assert flagged["beta"] == ["1 episode(s) missing: 1"]
    assert flagged["gamma"] == ["episode 1: fingerprint differs"]
    assert flagged["delta"] == ["1 episode(s) missing: 1"]
    assert flagged["eps"] == ["1 episode(s) beyond the reveal's count 1"]
    assert flagged["zeta"] == ["the reveal does not count this agent's episodes"]
    assert flagged["eta"] == ["1 episode(s) missing: 0"]
    assert flagged["(unreadable)"] == ["x.jsonl: no header"]


def test_the_reveal_counts_each_agents_episodes_from_the_gateway_index(tmp_path):
    rows = [
        {"type": "start", "agent_id": "a", "episode_no": 0},
        {"type": "start", "agent_id": "b", "episode_no": 0},
        {"type": "end", "episode_id": "SB-a-000000"},
        {"type": "start", "agent_id": "a", "episode_no": 1},
    ]
    (tmp_path / "episodes.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    assert episode_counts(tmp_path) == {"a": 2, "b": 1}
    rows.append({"type": "start", "agent_id": "b", "episode_no": 2})
    (tmp_path / "episodes.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    with pytest.raises(SeasonError, match="gap"):
        episode_counts(tmp_path)


def test_a_season_may_fix_how_many_episodes_an_agent_plays():
    fixed, _ = make_commitment("s", "chain", 1000, "v0.111.0", LIMITS, engine="e" * 64, episodes=3)
    assert fixed["episodes"] == 3
    # A season that fixes none says nothing, so its id is what it was.
    assert "episodes" not in _commit()[0]
    with pytest.raises(SeasonError, match="at least one"):
        make_commitment("s", "chain", 1000, "v0.111.0", LIMITS, engine="e" * 64, episodes=0)

    def played(agent: str, n: int, character: str = "Regent", first: int = 0) -> list[dict]:
        return [
            {
                "agent_id": agent,
                "episode_no": first + i,
                "ok": True,
                "status": "won",
                "character": character,
                "ascension": 10,
            }
            for i in range(n)
        ]

    # The count is per agent and character (and ascension and mode): "both"
    # finished its Regent entry and stopped its Silent one early.
    results = played("full", 3) + played("both", 3) + played("both", 2, "Silent", first=3)
    started = {"full": 3, "both": 5}
    rows, flagged = judge(results, started, 3)
    assert flagged == {"both: Silent A10": ["started 2 of the season's 3 episodes"]}
    assert [(r["agent_id"], r["character"], r["finished"]) for r in rows] == [
        ("both", "Regent", 3),
        ("full", "Regent", 3),
    ]
    # A season without a count scores whatever an agent started.
    rows, flagged = judge(results, started)
    assert flagged == {} and len(rows) == 3


def test_a_header_must_run_under_the_committed_parameters():
    commitment, _ = _commit()
    header = {
        "game_version": "v0.111.0",
        "engine_hash": "e" * 64,
        "view_version": commitment["view_version"],
        "limits": dict(LIMITS),
    }
    assert _against_commitment(header, commitment) is None
    # The view is frozen for the season: another version, or none, is refused.
    assert "view_version" in _against_commitment({**header, "view_version": "9.9"}, commitment)
    unversioned = {k: v for k, v in header.items() if k != "view_version"}
    assert "view_version" in _against_commitment(unversioned, commitment)
    # A season committed before the view had a version names none and checks none.
    old_season = {k: v for k, v in commitment.items() if k != "view_version"}
    assert _against_commitment(unversioned, old_season) is None
    assert _against_commitment({**header, "game_version": "v0.113.0"}, commitment)
    assert _against_commitment({**header, "engine_hash": "f" * 64}, commitment)
    looser = {**header, "limits": {**LIMITS, "decision_deadline": 6000.0}}
    assert "limits" in _against_commitment(looser, commitment)


# ── end to end: commit → season server → bots → reveal → leaderboard ────────

# The season test's own limits: three refused actions end an episode.
E2E_LIMITS = {**LIMITS, "max_invalid": 3}
# Real decisions each episode plays before it gives up.
REAL_STEPS = 3


def _play_briefly(env: VecEnv, rnd: random.Random) -> None:
    """A few real decisions per episode, then refused actions until it is lost.

    This keeps the host work small and fixed (GH #1973). A random bot playing
    to the end takes 60 to several hundred decisions, and each one waits
    through several of the host's 1 ms polling sleeps. The test replays every
    episode two or three times, so full games cost it 48 s on an idle box and
    over 600 s under gate load. `test_spire_bench_gateway` plays to the end.
    """
    obs = env.observations()
    for _ in range(REAL_STEPS):
        obs = env.step([random_action(o, rnd) if o else None for o in obs])
    for _ in range(E2E_LIMITS["max_invalid"]):
        obs = env.step([{"action": "no_such_action"} if o else None for o in obs])
    assert env.all_done()


@pytest.mark.oracle
def test_a_season_runs_from_commitment_to_a_verified_leaderboard(tmp_path, monkeypatch):
    import sts2_client

    # A host that stops answering fails the step that waits on it, well
    # before pytest-timeout, instead of after 300 s per reply (GH #1973).
    monkeypatch.setenv(sts2_client.REPLY_TIMEOUT_ENV, "120")
    sdir = tmp_path / "season"
    sdir.mkdir()
    commitment, k = make_commitment("s-e2e", "chain", 1000, sts2_client.GAME_VERSION, E2E_LIMITS)
    (sdir / "K.secret").write_text(k.hex() + "\n", encoding="utf-8")
    (sdir / "commitment.json").write_text(json.dumps(commitment), encoding="utf-8")
    bench_json = tmp_path / "bench.json"
    bench_json.write_text(
        json.dumps(
            {
                "season": {"dir": str(sdir), "drand_randomness": RANDOMNESS.hex()},
                "agents": TOKENS,
                "state_dir": str(tmp_path / "state"),
            }
        ),
        encoding="utf-8",
    )
    config = Config.load(bench_json)
    assert config.season_id == season_id(commitment) and config.limits.max_invalid == 3

    with gateway(tmp_path, config=config) as (url, _):
        receipts = {}
        for token, n in (("tok-alpha", 1), ("tok-beta", 2)):
            bench = SpireBench(url, token)
            assert bench.info()["season_id"] == config.season_id
            env = VecEnv(bench, "Silent", 0, n)
            env.reset()
            _play_briefly(env, random.Random(n))
            assert {s["outcome"]["reason"] for s in env.states} == {"invalid_actions"}
            receipts |= env.receipts()
        # The site's live standings are the gateway's open endpoints.
        live = bench_site.live_scores(url, commitment)
        assert {r["agent_id"]: r["finished"] for r in live} == {"alpha": 1, "beta": 2}
        with pytest.raises(bench_site.SiteError, match="another season"):
            bench_site.live_scores(url, {**commitment, "season": "another"})
        pages = bench_site.write_season(
            tmp_path / "pages", bench_site.make_board(commitment, live, bench_site.LIVE)
        )
        assert "Live, not verified." in (pages / "index.html").read_text(encoding="utf-8")

    transcripts = sorted((tmp_path / "state" / "transcripts").glob("*.jsonl"))
    assert len(transcripts) == 3
    reveal = tmp_path / "reveal.json"
    counts = episode_counts(tmp_path / "state")
    assert counts == {"alpha": 1, "beta": 2}
    reveal.write_text(json.dumps(make_reveal(commitment, k, RANDOMNESS, counts)), encoding="utf-8")

    site = tmp_path / "site"
    board = build(reveal, site, transcripts)
    assert {r["agent_id"]: r["finished"] for r in board["scores"]} == {"alpha": 1, "beta": 2}
    assert board["not_scored"] == {}
    assert {e["episode_id"]: e["fingerprint"] for e in board["episodes"]} == receipts
    page = (site / "index.html").read_text(encoding="utf-8")
    assert "s-e2e" in page and "alpha" in page
    assert {p.name for p in site.iterdir()} >= {"index.html", "leaderboard.json", "reveal.json"}

    # The season's public pages from the verified board: each entry's episodes
    # carry the receipts the agents hold.
    monkeypatch.setattr(
        sys,
        "argv",
        ["bench-site", str(tmp_path / "pages"), "--leaderboard", str(site / "leaderboard.json")],
    )
    assert bench_site.main() == 0
    assert "Verified." in (pages / "index.html").read_text(encoding="utf-8")
    beta = (pages / "entries" / "beta.html").read_text(encoding="utf-8")
    mine = {eid: fp for eid, fp in receipts.items() if eid.startswith("SB-beta-")}
    assert len(mine) == 2
    assert all(eid in beta and fp in beta for eid, fp in mine.items())
    assert not any(eid in beta for eid in receipts if eid not in mine)

    # Leaving out beta's last episode keeps beta off the board.
    kept = [t for t in transcripts if t.name != "SB-beta-000001.jsonl"]
    board = build(reveal, tmp_path / "site2", kept)
    assert [r["agent_id"] for r in board["scores"]] == ["alpha"]
    assert board["not_scored"]["beta"] == ["1 episode(s) missing: 1"]

    # A reveal with another beacon value gives another key: nothing replays.
    other = tmp_path / "other.json"
    bad = make_reveal(commitment, k, hashlib.sha256(b"x").digest(), counts)
    other.write_text(json.dumps(bad), encoding="utf-8")
    board = build(other, tmp_path / "site3", transcripts)
    assert board["scores"] == [] and set(board["not_scored"]) == {"alpha", "beta"}
