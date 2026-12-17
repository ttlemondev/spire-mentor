"""`ppo.e2e.rseval`: evaluation on the Rust env plays the reference's games.

The reference is `env.E2EEnv` with `net.make_student` (`net.TokenizerRows`, padded
forward). `rseval.make_env` must hand the policy the same rows (every array of the
row batch, `priv=False`) and end the same runs; `rseval.make_student` must choose as
the reference does on them. The full-panel comparison (2,000 DEV seeds per
character) is in the module doc; these tests hold the pieces.
"""

from __future__ import annotations

import random

import numpy as np
import pytest
import sts2_client
import torch
from ppo.e2e import evaluate, factory, rseval
from ppo.e2e import net as N
from ppo.e2e.env import E2EEnv

SEED = 1_310_000_000


@pytest.fixture(autouse=True, scope="module")
def _campaign_process():
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sts2_client, "GAME_VERSION", factory.GAME_VERSION)
        yield


def _same_rows(a: dict[str, np.ndarray], b: dict[str, np.ndarray]) -> list[str]:
    """The keys of row batches `a` and `b` that differ (`run_uid` is the
    tokenizer's own counter and the policy never reads it)."""
    keys = (set(a) | set(b)) - {"run_uid"}
    return sorted(
        k
        for k in keys
        if k not in a
        or k not in b
        or a[k].shape != b[k].shape
        or not np.array_equal(a[k], b[k], equal_nan=True)
    )


@pytest.mark.parametrize("seed", [SEED, SEED + 1])
def test_rust_rows_are_the_tokenizers_rows_through_a_run(seed: int) -> None:
    rng = random.Random(seed)
    py, rs = E2EEnv(seed), rseval.make_env(seed)
    tok, rows = N.TokenizerRows(), rseval.RsRows()
    tok.begin_run(seed)
    a, b = py.reset(), rs.reset()
    n = 0
    while evaluate.is_decision(a):
        assert evaluate.is_decision(b), f"step {n}: the Rust run ended first"
        assert len(a.members) == len(b.members), f"step {n}"
        assert _same_rows(tok(a), rows(b)) == [], f"step {n}"
        assert py.rm.total_floor() == rs.rm.total_floor()
        choice = rng.randrange(len(a.members))
        a, b = py.step(choice), rs.step(choice)
        n += 1
    assert not evaluate.is_decision(b)
    assert (a.outcome, a.won, a.steps) == (b.outcome, b.won, b.steps)
    assert n > 20


def test_rm_is_read_once_per_step() -> None:
    """`evaluate` reads `env.rm` every decision (the boss tracker); the Rust env
    copies the run on each read, so the adapter keeps one copy until the next step."""
    env = rseval.make_env(SEED)
    env.reset()
    first = env.rm
    assert env.rm is first
    env.step(0)
    assert env.rm is not first


def test_the_packed_student_chooses_as_the_reference_does(tmp_path) -> None:
    torch.manual_seed(0)
    net = N.E2ENet(N.NetConfig(num_hidden=64, dim=64, n_layers=2, ffn=176, head_hidden=64))
    with torch.no_grad():
        for head in (net.head_combat, net.head_ooc):
            head.out.weight.mul_(30.0)  # O(1) logits, so the argmax means something
    ckpt = tmp_path / "student.pt"
    N.save_checkpoint(ckpt, net)
    ref, ours = N.make_student(ckpt), rseval.make_student(ckpt)
    seen = []
    for seed in range(SEED, SEED + 4):
        ref.begin_run(seed)
        py, rs = E2EEnv(seed), rseval.make_env(seed)
        a, b = py.reset(), rs.reset()
        while evaluate.is_decision(a):
            (want,) = ref.act_decisions([a])
            (got,) = ours.act_decisions([b])
            assert got == want, f"seed {seed} step {len(seen)}"
            seen.append(ours.row(b))
            a, b = py.step(want), rs.step(got)
        assert (a.outcome, a.steps) == (b.outcome, b.steps)
    assert len(seen) > 20
    # A batch of rows from several runs, as `evaluate --games` sends them: one
    # packed call chooses as one padded call.
    rb = N.concat_rows(seen)
    assert ours.act(rb) == ref.act(rb)


def test_an_empty_batch_chooses_nothing(tmp_path) -> None:
    ckpt = tmp_path / "student.pt"
    N.save_checkpoint(ckpt, N.E2ENet(N.NetConfig(dim=64, n_layers=1, ffn=176)))
    rb = N.concat_rows([])
    assert rseval.make_student(ckpt).act(rb) == []
