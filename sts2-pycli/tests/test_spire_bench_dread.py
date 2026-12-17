"""Spire Bench Dread episodes (GH #2153): the request, the transcript's
identity, the verifier and the scores. Game-free except the last test."""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path

import pytest
import sts2_client
from fastapi import HTTPException
from spire_bench import gateway as gateway_module
from spire_bench.chain import IDENTITY_FIELDS, digest, new_chain
from spire_bench.client import SpireBench, VecEnv
from spire_bench.episode import Limits
from spire_bench.gateway import Bench, Config, StartRequest
from spire_bench.leaderboard import _mode
from spire_bench.protocol import DREAD, STANDARD, modes_for
from spire_bench.scoring import score
from spire_bench.verify import _check_header, verify
from test_spire_bench_gateway import SEASON_KEY, TOKENS, _play_out, gateway

LIMITS = Limits(decision_deadline=600.0, run_deadline=3600.0, max_invalid=20, max_rounds=100)


def _header(**extra: object) -> dict[str, object]:
    return {
        "type": "header",
        "protocol": "0.3",
        "episode_id": "SB-alpha-000000",
        "agent_id": "alpha",
        "episode_no": 0,
        "character": "Ironclad",
        "ascension": 10,
        "label": "SB-alpha-000000",
        "game_version": "v0.114.0",
        "engine_hash": "0" * 64,
        "limits": {},
        "season_id": None,
        **extra,
    }


def test_dread_starts_on_v0113_and_later():
    assert modes_for("v0.111.0") == (STANDARD,)
    assert DREAD in modes_for("v0.113.0")
    assert DREAD in modes_for("v0.114.0")
    assert DREAD in modes_for("v0.115.0")


def test_a_standard_header_keeps_its_fingerprint():
    """The header names no mode on a standard run, so every transcript
    written before Dread keeps its chain."""
    import hashlib

    header = _header()
    old = hashlib.sha256()
    old.update(("identity:" + digest({k: header.get(k) for k in IDENTITY_FIELDS})).encode())
    assert new_chain(header).hexdigest() == old.hexdigest()
    assert new_chain(_header(game_mode=DREAD)).hexdigest() != old.hexdigest()


def test_the_verifier_holds_start_run_to_the_headers_mode():
    def start(**extra: object) -> list[dict[str, object]]:
        cmd = {
            "cmd": "start_run",
            "character": "Ironclad",
            "ascension": 10,
            "seed": "SB-alpha-000000",
            **extra,
        }
        return [{"type": "command", "cmd": cmd}]

    assert _check_header(_header(), start()) is None
    assert _check_header(_header(game_mode=DREAD), start(game_mode=DREAD)) is None
    assert _check_header(_header(game_mode=DREAD), start()) is not None
    assert _check_header(_header(), start(game_mode=DREAD)) is not None


def test_dread_and_standard_win_rates_never_pool():
    eps = [
        {"agent_id": "a", "character": "Ironclad", "ascension": 10, "status": "won"},
        {"agent_id": "a", "character": "Ironclad", "ascension": 10, "status": "lost"},
        {
            "agent_id": "a",
            "character": "Ironclad",
            "ascension": 10,
            "game_mode": DREAD,
            "status": "lost",
        },
    ]
    rows = {r["game_mode"]: r for r in score(eps)}
    assert (rows[STANDARD]["finished"], rows[STANDARD]["won"]) == (2, 1)
    assert (rows[DREAD]["finished"], rows[DREAD]["won"]) == (1, 0)
    assert _mode(rows[DREAD]) == " Dread"
    assert _mode(rows[STANDARD]) == ""


def _bench(tmp_path: Path, game_version: str, monkeypatch: pytest.MonkeyPatch) -> Bench:
    # A gateway hashes the game's DLL when it is built. These tests start
    # nothing, and the public export has no DLL to hash.
    monkeypatch.setattr(gateway_module, "engine_hash", lambda version=None: "ab" * 32)
    bench = Bench(
        Config(
            season_key=SEASON_KEY,
            agents=dict(TOKENS),
            state_dir=tmp_path / "state",
            limits=LIMITS,
        )
    )
    bench.game_version = game_version
    return bench


@pytest.mark.parametrize(
    ("game_version", "ascension", "why"),
    [
        ("v0.111.0", 10, "game_mode must be one of standard on v0.111.0"),
        ("v0.114.0", 5, "a dread run is ascension 10"),
    ],
)
def test_a_dread_request_the_game_cannot_start_is_refused(
    tmp_path, monkeypatch, game_version, ascension, why
):
    bench = _bench(tmp_path, game_version, monkeypatch)
    req = StartRequest(character="Ironclad", ascension=ascension, game_mode=DREAD)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(bench.start("alpha", req))
    assert (exc.value.status_code, exc.value.detail) == (400, why)
    assert not bench.records, "nothing started"


def test_an_unknown_mode_is_refused(tmp_path, monkeypatch):
    bench = _bench(tmp_path, "v0.114.0", monkeypatch)
    req = StartRequest(character="Ironclad", ascension=10, game_mode="blitz")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(bench.start("alpha", req))
    assert exc.value.status_code == 400


# ── with the referee host ───────────────────────────────────────────────────


@pytest.mark.oracle
@pytest.mark.skipif(
    DREAD not in modes_for(sts2_client.GAME_VERSION),
    reason="GameMode.Dread exists from v0.113.0 (gate-full runs v0.113.0 and v0.114.0)",
)
def test_a_dread_episode_plays_verifies_and_scores_apart(tmp_path):
    with gateway(tmp_path) as (url, config):
        bench = SpireBench(url, "tok-alpha")
        assert DREAD in bench.info()["game_modes"]
        dread = VecEnv(bench, "Ironclad", 10, 1, game_mode=DREAD)
        dread.reset()
        _play_out(dread, random.Random(3))
        standard = VecEnv(bench, "Ironclad", 10, 1)
        standard.reset()
        _play_out(standard, random.Random(3))
        rows = {r["game_mode"]: r for r in bench.scores()}
        assert rows[DREAD]["finished"] == 1 and rows[STANDARD]["finished"] == 1
    (ep,) = dread.states
    path = config.state_dir / "transcripts" / f"{ep['episode_id']}.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["game_mode"] == DREAD
    assert rows[1]["cmd"]["game_mode"] == DREAD
    result = asyncio.run(verify(path, SEASON_KEY))
    assert result["ok"], result
    assert result["game_mode"] == DREAD
