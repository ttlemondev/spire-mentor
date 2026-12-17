"""Instinct's policy-row dumps become decision rows the fidelity card can read."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from bench_agents.rows_to_fidelity_dump import MAP_DTYPE, Schema, convert
from spire_bench import fidelity

SCHEMA = """
pub const SCTX_SLOTS: [&str; 1] = ["S_SLOT"];
pub const X_CAT: [&str; 2] = ["X_ID_MAIN", "X_KIND"];
pub const SCTX_CONT: [&str; SCTX_N_CONT] = ["R_HP"];
pub const X_CONT: [&str; 2] = ["DMG", "X_KIND"];
pub const SECTIONS: [&str; 4] = ["STATE", "HAND", "BOSS", "MAP"];
"""
STATE, HAND, BOSS, MAP = range(4)


def tok(sec: int, *, main: int = 0, kind: int = 0, hp: float = 0.0, dmg: float = 0.0) -> list[Any]:
    return [sec, 0, [0, main, kind], [hp, dmg, 0.0]]


def row(toks: list[list[Any]], *, floor: int = 1, dtype: int = 1, cls: int = 0) -> dict[str, Any]:
    return {
        "act": 1,
        "floor": floor,
        "dtype": dtype,
        "turn": 1,
        "fight": 0,
        "toks": toks,
        "cls_tok": [cls],
        "cls_kind": [7],
        "pool_tok": [cls],
        "pool_vid": [5],
        "pool_w": [1.0],
    }


@pytest.fixture
def schema(tmp_path: Path) -> Schema:
    path = tmp_path / "schema.rs"
    path.write_text(SCHEMA, encoding="utf-8")
    return Schema(path)


def _write(folder: Path, name: str, rows: list[dict[str, Any]]) -> None:
    folder.mkdir(exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in rows)
    if name.endswith(".gz"):
        with gzip.open(folder / name, "wt", encoding="utf-8") as fh:
            fh.write(text)
    else:
        (folder / name).write_text(text, encoding="utf-8")


def _card(tmp_path: Path, schema: Schema, pairs: dict[str, tuple[list, list]]) -> dict[str, Any]:
    rows, out = tmp_path / "rows", tmp_path / "out"
    for seed, (native, view) in pairs.items():
        _write(rows, f"n_{seed}.jsonl", native)
        _write(rows, f"r_{seed}.jsonl.gz", view)
    seeds, single = convert(rows, out, schema)
    assert seeds == sorted(pairs)
    assert single == []
    for arm in ("native", "view"):
        results = "".join(json.dumps({"seed": s, "won": True}) + "\n" for s in pairs)
        (out / arm / "results.jsonl").write_text(results, encoding="utf-8")
    return fidelity.card(fidelity.Arm.read(out / "native"), fidelity.Arm.read(out / "view"))


def test_what_the_net_cannot_tell_apart_is_no_difference(tmp_path, schema):
    hand = [tok(HAND, main=3, dmg=6.0), tok(HAND, main=4, dmg=9.0)]
    native = [
        row([tok(BOSS, main=11), tok(STATE, hp=0.5)], floor=0, dtype=8),
        row([tok(STATE, hp=0.5), *hand], cls=1),
    ]
    view = [
        # Before the first map the view cannot name the boss.
        row([tok(BOSS), tok(STATE, hp=0.5)], floor=0, dtype=8),
        # The route the map screen draws: rows no decision used.
        row([tok(MAP, main=1)], dtype=MAP_DTYPE),
        row([tok(MAP, main=2)], dtype=MAP_DTYPE),
        # The same tokens in another order; the class still names token 3.
        row([hand[1], tok(STATE, hp=0.5), hand[0]], cls=2),
    ]
    card = _card(tmp_path, schema, {"A": (native, view)})
    assert card["inputs"]["identical"] == 1
    assert card["inputs"]["by_feature"] == []


def test_a_difference_is_named_by_section_and_column(tmp_path, schema):
    base = [tok(STATE, hp=0.5), tok(HAND, main=3, dmg=6.0)]
    pairs = {
        "hp": ([row(base)], [row([tok(STATE, hp=0.4), base[1]])]),
        "dmg": ([row(base)], [row([base[0], tok(HAND, main=3, dmg=7.0)])]),
        # A column that was zero on one side is absent there, and still named.
        "kind": ([row(base)], [row([base[0], tok(HAND, main=3, kind=2, dmg=6.0)])]),
        "more": ([row(base)], [row([*base, tok(HAND, main=9)])]),
        # The same tokens, and the class names another of them.
        "class": (
            [row([*base, tok(HAND, main=4)], cls=1)],
            [row([*base, tok(HAND, main=4)], cls=2)],
        ),
        # A map row that the row after it does not explain stays, and differs.
        "map": (
            [row(base)],
            [row([tok(MAP, main=1)], dtype=MAP_DTYPE), row([tok(STATE, hp=0.4), base[1]])],
        ),
    }
    card = _card(tmp_path, schema, pairs)
    assert card["inputs"]["identical"] == 0
    out = tmp_path / "out"
    native, view = fidelity.Arm.read(out / "native"), fidelity.Arm.read(out / "view")
    first = dict.fromkeys(pairs, 0)
    n, v = native.rows_at(first), view.rows_at(first)
    named = {seed: fidelity.first_feature(n[seed], v[seed]) for seed in pairs}
    assert named == {
        "hp": "tokens.STATE[].R_HP",
        "dmg": "tokens.HAND[].DMG",
        "kind": "tokens.HAND[].X_KIND",
        "more": "count.HAND",
        "class": "classes[].token.X_ID_MAIN",
        "map": fidelity.OTHER_DECISION,
    }


def test_a_continuous_column_keeps_its_own_name(schema):
    # X_KIND names a categorical and a continuous column in the fake schema.
    section, cols = schema.token([HAND, 4, [0, 0, 2], [0.0, 0.0, 0.25]])
    assert section == "HAND"
    assert cols == {"flags": 4, "X_KIND": 2, "X_KIND.cont": 0.25}


def test_a_seed_with_one_file_is_left_out_and_named(tmp_path, schema):
    rows = tmp_path / "rows"
    _write(rows, "n_1.jsonl", [row([tok(STATE)])])
    _write(rows, "r_1.jsonl", [row([tok(STATE)])])
    _write(rows, "n_2.jsonl", [row([tok(STATE)])])
    _write(rows, "r_3.trace.jsonl", [])
    assert convert(rows, tmp_path / "out", schema) == (["1"], ["2"])
