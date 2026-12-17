"""Evaluation on the Rust env: the games of `env.E2EEnv`, tokenized in Rust.

    python -m ppo.e2e.evaluate run ARM PANEL N SEED --procs 4 --games 128 \\
        --env ppo.e2e.rseval:make_env --policy ppo.e2e.rseval:make_student --ckpt CKPT

`ppo.e2e.eval_runner --rust-env` runs a lane's evals this way. Against the
reference (`env.E2EEnv`, `net.make_student`, 18 x 32) it costs ~4.5x less CPU and
~half the GPU time for the same games in the same wall time (the i9 laptop, 2026-12-04):

- `make_env` is `rsenv.RsE2EEnv` with the policy's tokens only (`priv=False`),
  adapted to `evaluate`'s env surface: a decision's `members` (`evaluate` reads
  only its length) and `rm`, which the Rust env hands out as a copy, kept until
  the next step. The Rust env steps a game several times faster than the Python
  one, so 4 processes with 128 games each keep up with 18 x 32 on the reference.
- `make_student` feeds the decision's Rust tokens (`RsRows`, equal to
  `net.TokenizerRows` on the same decision: `tests/e2e/test_rseval.py`) to
  `E2ENet.policy_packed`, which computes no padded token: the padded
  `act_greedy`'s logits up to float rounding.

The results equal the reference's up to that rounding: on the 2,000 DEV seeds, for
all six characters, every seed matched but one each on Regent and the Fool, no
more than the reference itself moves when only its `--games` changes (batch
composition). Keep the reference for TEST.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import torch

from .env import E2ETerminal, EnvConfig
from .net import StudentPolicy, to_packed
from .rsenv import RsDecision, RsE2EEnv

ENV = "ppo.e2e.rseval:make_env"
POLICY = "ppo.e2e.rseval:make_student"


class RsEvalEnv:
    """`evaluate`'s env (`reset`, `step(class)`, `rm`) on an `RsE2EEnv`."""

    def __init__(self, seed: int, *, cfg: EnvConfig | None = None) -> None:
        self._env = RsE2EEnv(seed, cfg=cfg or EnvConfig(), priv=False)
        self._rm: Any = None

    @property
    def rm(self) -> Any:
        if self._rm is None:
            self._rm = self._env.rm
        return self._rm

    def reset(self) -> RsDecision | E2ETerminal:
        return self._out(self._env.reset())

    def step(self, choice: int) -> RsDecision | E2ETerminal:
        return self._out(self._env.step(int(choice)))

    def _out(self, out: RsDecision | E2ETerminal) -> RsDecision | E2ETerminal:
        self._rm = None
        if isinstance(out, RsDecision) and out.members is None:
            out.members = range(out.n_classes)
        return out


def make_env(seed: int) -> RsEvalEnv:
    """`evaluate`'s `--env ppo.e2e.rseval:make_env`."""
    return RsEvalEnv(seed)


class RsRows:
    """`StudentPolicy.encode_row` on an `RsDecision`: its Rust-tokenized row as a
    one-row row batch, what `net.TokenizerRows` builds from an `E2EDecision`."""

    def __call__(self, d: Any) -> dict[str, np.ndarray]:
        from . import tokens

        return tokens.row_batch([d.tok], run_uid=[0], t=[d.row])


class PackedStudent(StudentPolicy):
    """`StudentPolicy` whose greedy forward is `E2ENet.policy_packed`."""

    @torch.no_grad()
    def act(self, rb: Any) -> list[int]:
        if len(rb["n_tok"]) == 0:
            return []
        logits = self.net.policy_packed(to_packed(rb, self.device), bf16=self.bf16)
        return [int(i) for i in logits.argmax(-1).cpu()]


def make_student(ckpt: Any, device: Any = "cpu", **kw: Any) -> StudentPolicy:
    """`evaluate`'s `--policy ppo.e2e.rseval:make_student`: the greedy student of
    checkpoint `ckpt` on `make_env`'s decisions."""
    return PackedStudent.from_checkpoint(ckpt, device=device, encode_row=RsRows(), **kw)
