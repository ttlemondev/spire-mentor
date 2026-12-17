"""Golden vectors for the Rust confirmed-flip combat search (`sts2_e2e::rsearch`, GH #2150).

The reference is `ppo.e2e.rsearch.CombatSearchPolicy._search` with `ppo.e2e.fgz`'s
helpers. Both live on the experiment branch `exp/rust-rollout`, not on main, so this
script runs there:

    cd <exp/rust-rollout checkout>/sts2-pycli
    PYTHONPATH=python .venv/bin/python <this file> <out.json>

The search is driven on a fake fight whose rollouts return scripted outcomes (no
engine, no net), so the vectors do not depend on the engine build: they pin the
world seeds (`fgz._h`), the candidate set, the pick rule (`fgz._rollout_t_pi`), the
confirmation and the utility (`fgz.terminal_utility`).

The Rust test `sts2-rs/crates/sts2-e2e/tests/rsearch_golden.rs` replays the file
(`tests/data/rsearch_golden.json`).
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import numpy as np

POTIONS = ["FirePotion", "HEART_OF_IRON", "BlockPotion", "FAIRY_IN_A_BOTTLE", "SwiftPotion"]


def _sp(rng: np.random.Generator, fgz: Any) -> Any:
    n = int(rng.integers(0, 4))
    pots0 = tuple(fgz._potion_canon(str(rng.choice(POTIONS))) for _ in range(n))
    hp0 = int(rng.integers(8, 80))
    if rng.random() < 0.15:
        return fgz.ShadowPrices(1.0, 0.0, tuple(0.0 for _ in pots0), pots0, hp0, hp0 + 10, True)
    return fgz.ShadowPrices(
        v0=float(rng.uniform(0.1, 0.95)),
        alpha_hp=float(rng.choice([1e-4, 0.0005, 0.004, 0.012])),
        alpha_pots=tuple(float(rng.uniform(0.0, 0.08)) for _ in pots0),
        pots0=pots0,
        hp0=hp0,
        max_hp=hp0 + int(rng.integers(0, 20)),
        is_final_boss=False,
    )


def _sp_json(sp: Any) -> dict[str, Any]:
    return {
        "v0": sp.v0,
        "alpha_hp": sp.alpha_hp,
        "alpha_pots": list(sp.alpha_pots),
        "pots0": list(sp.pots0),
        "hp0": sp.hp0,
        "max_hp": sp.max_hp,
        "is_final_boss": sp.is_final_boss,
    }


def _outcome(rng: np.random.Generator, sp: Any, quality: float) -> list[Any]:
    won = bool(rng.random() < 0.55 + 0.4 * quality)
    hp = int(np.clip(sp.hp0 - rng.integers(0, 30) + int(12 * quality), 0 if not won else 1, 99))
    held = [p for p in sp.pots0 if rng.random() < 0.6 + 0.3 * quality]
    if rng.random() < 0.1:
        held.append("FirePotion")
    # the belief view names potions UPPER_SNAKE; a run manager PascalCase
    if rng.random() < 0.5:
        held = [p.title().replace("_", "") for p in held]
    return [won, hp, held]


def main(out: str) -> None:
    import sts2_rs

    # Only the reference branch has these two modules.
    fgz: Any = importlib.import_module("ppo.e2e.fgz")
    rsearch: Any = importlib.import_module("ppo.e2e.rsearch")

    rng = np.random.default_rng(2150)
    doc: dict[str, Any] = {
        "reference": subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip(),
        "h": [],
        "t_pi": [],
        "utility": [],
        "search": [],
    }
    for args in (
        ("psw", 241000000, 57, 0),
        ("psc", 241000000, 57, 7),
        ("psw", 0, 0, 0),
        ("psw", -3, 12, 1),
        ("psc", 9007199254740993, 1234, 11),
    ):
        h = fgz._h(*args)
        doc["h"].append({"args": list(args), "h": h, "world": h % (1 << 31)})

    for _ in range(40):
        n = int(rng.integers(2, 10))
        p = rng.dirichlet(np.full(n, rng.choice([0.3, 1.0, 3.0])))
        raw_logp = np.log(np.clip(p, 1e-12, 1.0))
        m = int(rng.integers(1, n + 1))
        cands = [int(c) for c in rng.permutation(n)[:m]]
        q = rng.uniform(0.0, 0.9, size=m) * rng.choice([1.0, 0.01, 0.0])
        cap = float(rng.choice([14.0, 1.0]))
        q_floor = float(rng.choice([0.002, 0.04, 0.008]))
        pi, qs = fgz._rollout_t_pi(raw_logp, cands, q, cap, q_floor)
        doc["t_pi"].append(
            {
                "raw_logp": raw_logp.tolist(),
                "cands": cands,
                "q": q.tolist(),
                "cap": cap,
                "q_floor": q_floor,
                "pi": pi.tolist(),
                "q_scaled": qs.tolist(),
            }
        )

    for _ in range(60):
        sp = _sp(rng, fgz)
        won, hp, pots = _outcome(rng, sp, float(rng.random()))
        doc["utility"].append(
            {
                "sp": _sp_json(sp),
                "won": won,
                "hp": hp,
                "pots": pots,
                "u": fgz.terminal_utility(sp, won, hp, pots),
            }
        )

    class FakeRollouts:
        n_live = 0

        def __init__(self, res: list[Any]) -> None:
            self._res = res

        def results(self) -> list[Any]:
            return self._res

    for case in range(120):
        n = int(rng.integers(2, 10))
        p = rng.dirichlet(np.full(n, rng.choice([0.3, 1.0, 3.0])))
        if rng.random() < 0.15:  # exact ties in the prior
            p[int(rng.integers(0, n))] = p[int(rng.integers(0, n))]
            p = p / p.sum()
        potion = [bool(rng.random() < 0.25) for _ in range(n)]
        keys = [f"use_potion:{i}" if potion[i] else f"play:{i}" for i in range(n)]
        members = [[i] for i in range(n)]
        room = str(rng.choice(["monster", "elite", "boss"]))
        sp = _sp(rng, fgz)
        opts = {
            "top_m": str(rng.choice([4, 2, 1])),
            "top_m_hard": str(rng.choice([0, 8])),
            "worlds": str(rng.choice([4, 2])),
            "confirm": str(rng.choice([8, 3, 1])),
            "z": str(rng.choice([1.0, 0.0, 2.0])),
            "potion": str(rng.choice([1, 1, 0])),
            "pure_q": str(rng.choice([0, 0, 1])),
            "cap": str(rng.choice([14.0, 3.0])),
            "hp_floor": "2.0",
        }
        quality = rng.random(n)
        if rng.random() < 0.5:  # make the net's pick the worst, so flips happen
            quality[int(np.argmax(p))] = 0.0
        calls: list[dict[str, Any]] = []

        class FakeFight:
            terminal = False

            def __init__(self, *_a: Any, **_k: Any) -> None:
                pass

            def members(self) -> list[list[int]]:
                return [list(m) for m in members]  # noqa: B023

            def keys(self) -> list[str]:
                return list(keys)  # noqa: B023

            def rollouts(self, cl: list[int], ws: list[int], _steps: int) -> FakeRollouts:
                table = [
                    [_outcome(rng, sp, float(quality[c])) for c in range(n)]  # noqa: B023
                    for _ in ws
                ]
                calls.append(  # noqa: B023
                    {"cands": [int(c) for c in cl], "seeds": [int(w) for w in ws], "table": table}
                )
                res = []
                for j in range(len(ws)):
                    for ci, c in enumerate(cl):
                        won, hp, pots = table[j][c]
                        res.append((ci, j, won, hp, sp.max_hp, pots))  # noqa: B023
                return FakeRollouts(res)

        setattr(sts2_rs, "E2eFight", FakeFight)  # noqa: B010
        pol = rsearch.CombatSearchPolicy(types.SimpleNamespace(meta={}), "Necrobinder", opts)
        d = types.SimpleNamespace(
            seed=int(rng.integers(0, 1 << 40)),
            row=int(rng.integers(0, 3000)),
            act=3 if sp.is_final_boss else int(rng.integers(1, 4)),
            floor=int(rng.integers(1, 50)),
            room=room,
            rm=None,
            cs=None,
            members=members,
            keys=keys,
        )
        gen = pol._search(d, sp, p, int(np.argmax(p)))
        try:
            next(gen)
            raise AssertionError("the fake fight asked for a policy answer")
        except StopIteration as stop:
            res = stop.value
        doc["search"].append(
            {
                "case": case,
                "opts": opts,
                "seed": d.seed,
                "row": d.row,
                "room": room,
                "p": p.tolist(),
                "potion": potion,
                "sp": _sp_json(sp),
                "calls": calls,
                "expect": {k: res[k] for k in ("p_top", "prior", "c_star", "took", "diff", "se")},
            }
        )
    Path(out).write_text(json.dumps(doc, separators=(",", ":")) + "\n", encoding="utf-8")
    flips = sum(1 for s in doc["search"] if s["expect"]["took"] != s["expect"]["prior"])
    tried = sum(1 for s in doc["search"] if len(s["calls"]) == 2)
    print(f"{len(doc['search'])} searches, {tried} confirmations, {flips} flips -> {out}")


if __name__ == "__main__":
    main(sys.argv[1])
