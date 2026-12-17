"""Instinct's policy-row dumps as decision rows for the fidelity card.

    python -m bench_agents.rows_to_fidelity_dump rows/ out/      # from sts2-pycli/, PYTHONPATH=python
    just bench-fidelity-card out/native out/view

``rows/`` holds one pair of files per seed, ``n_<seed>.jsonl`` (Instinct in
the Rust engine) and ``r_<seed>.jsonl`` (Instinct through the view), each
written with ``STS2_E2E_ROW_DUMP``; ``.jsonl.gz`` is read too. A seed with
one file only is left out and named. The output is the dump format of
``spire-bench/ADAPTER-GUIDE.md``, 2.6: ``out/native/decisions.jsonl`` and
``out/view/decisions.jsonl``. Put each arm's episode rows next to them
(``--native-results``, ``--view-results`` copy a summary file in).

A policy row is a list of tokens: a section, flags, categorical columns and
continuous columns. The card names a first difference by a path into
``input``, so a token becomes an object keyed by column name
(``sts2-e2e/src/schema.rs``) under its section, with the zero columns left
out. What the net cannot tell apart must not count as a difference:

- **Token order.** The net has no positional embedding, so the tokens of a
  section are sorted, and a class or a pool entry names its token by content,
  not by position.
- **Rows no decision used.** The through-view side also dumps the route the
  map screen draws: a run of map rows the native side has no counterpart
  for. They are dropped when the row after them matches the native one.
- **The Neow boss token.** Before the first map the native side names the
  act's boss and the view cannot (GH #1662), so the boss id is left out of
  the rows of floor 0.

These are the rules of ``seed_match/first_input_diff.py`` (the experiment
``2026-11-21-spire-bench-paired``).
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

SCHEMA = Path(__file__).resolve().parents[3] / "sts2-rs/crates/sts2-e2e/src/schema.rs"
#: The decision type of a map row (``X_DTYPE``).
MAP_DTYPE = 9


def _names(src: str, const: str) -> list[str]:
    m = re.search(rf"pub const {const}: \[&str; [A-Z_0-9]+\] = \[(.*?)\];", src, re.S)
    if m is None:
        raise SystemExit(f"{SCHEMA}: no {const}")
    return re.findall(r'"([^"]+)"', m.group(1))


class Schema:
    """The names of a token's sections and columns."""

    def __init__(self, path: Path = SCHEMA) -> None:
        src = path.read_text(encoding="utf-8")
        self.sections = _names(src, "SECTIONS")
        self.cat = _names(src, "SCTX_SLOTS") + _names(src, "X_CAT")
        cont = _names(src, "SCTX_CONT") + _names(src, "X_CONT")
        # A continuous column that shares a categorical one's name keeps both.
        taken = set(self.cat) | {"flags"}
        self.cont = [f"{n}.cont" if n in taken else n for n in cont]

    def token(self, tok: list[Any]) -> tuple[str, dict[str, Any]]:
        """``(section, {column: value})`` of one token, zero columns left out."""
        sec, flags, cat, cont = tok
        out: dict[str, Any] = {"flags": flags} if flags else {}
        out.update({self.cat[i]: v for i, v in enumerate(cat) if v})
        out.update({self.cont[i]: v for i, v in enumerate(cont) if v})
        return self.sections[sec], out


def _canon(x: Any) -> str:
    return json.dumps(x, sort_keys=True)


def decision(row: dict[str, Any], schema: Schema) -> dict[str, Any]:
    """One policy row as ``{act, floor, kind, input}``."""
    toks = [schema.token(t) for t in row["toks"]]
    if row["floor"] == 0:
        for sec, cols in toks:
            if sec == "BOSS":
                cols.pop("X_ID_MAIN", None)
    by_section: dict[str, list[dict[str, Any]]] = {}
    for sec, cols in toks:
        by_section.setdefault(sec, []).append(cols)
    # The row's own order of sections: a first difference is then the one the
    # row shows first, as in ``first_input_diff.py``.
    order = list(by_section)
    pool = [
        {"section": toks[t][0], "token": toks[t][1], "id": vid, "weight": w}
        for t, vid, w in zip(row["pool_tok"], row["pool_vid"], row["pool_w"], strict=True)
    ]
    return {
        "act": row["act"],
        "floor": row["floor"],
        "kind": f"dtype_{row['dtype']}",
        "input": {
            # First, so that a token more or fewer is named by its section.
            "count": {s: len(by_section[s]) for s in order},
            "tokens": {s: sorted(by_section[s], key=_canon) for s in order},
            "classes": [
                {"kind": kind, "section": toks[t][0], "token": toks[t][1]}
                for t, kind in zip(row["cls_tok"], row["cls_kind"], strict=True)
            ],
            "pool": sorted(pool, key=_canon),
        },
    }


def _open(path: Path) -> IO[str]:
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open(encoding="utf-8")


def _decisions(path: Path, schema: Schema) -> list[tuple[int, dict[str, Any], str]]:
    """``(decision type, decision row, the input's canonical form)`` per row."""
    out = []
    with _open(path) as fh:
        for line in fh:
            if line.strip():
                row = json.loads(line)
                d = decision(row, schema)
                out.append((row["dtype"], d, _canon(d["input"])))
    return out


def align(
    native: list[tuple[int, dict[str, Any], str]], view: list[tuple[int, dict[str, Any], str]]
) -> Iterator[dict[str, Any]]:
    """The through-view rows without the map rows no decision used."""
    i = j = 0
    while j < len(view):
        if i < len(native) and native[i][2] != view[j][2]:
            k = j
            while k < len(view) and view[k][0] == MAP_DTYPE and view[k][2] != native[i][2]:
                k += 1
            if j < k < len(view) and view[k][2] == native[i][2]:
                j = k
                continue
        yield view[j][1]
        i += 1
        j += 1


def pairs(rows: Path) -> tuple[dict[str, tuple[Path, Path]], list[str]]:
    """``({seed: (native file, view file)}, seeds with one file only)``."""
    found: dict[str, dict[str, Path]] = {}
    for p in sorted(rows.iterdir()):
        # Not ``n_<seed>.trace.jsonl``: the play trace next to a dump.
        m = re.fullmatch(r"([nr])_([^.]+)\.jsonl(\.gz)?", p.name)
        if m:
            found.setdefault(m.group(2), {})[m.group(1)] = p
    both = {s: (f["n"], f["r"]) for s, f in found.items() if len(f) == 2}
    return both, sorted(s for s, f in found.items() if len(f) == 1)


def convert(rows: Path, out: Path, schema: Schema | None = None) -> tuple[list[str], list[str]]:
    """Write ``out/native/decisions.jsonl`` and ``out/view/decisions.jsonl``.

    Returns ``(seeds written, seeds left out for a missing file)``.
    """
    schema = schema or Schema()
    both, single = pairs(rows)
    (out / "native").mkdir(parents=True, exist_ok=True)
    (out / "view").mkdir(parents=True, exist_ok=True)
    with (
        (out / "native" / "decisions.jsonl").open("w", encoding="utf-8") as nat,
        (out / "view" / "decisions.jsonl").open("w", encoding="utf-8") as thr,
    ):
        for seed, (nf, rf) in both.items():
            native, view = _decisions(nf, schema), _decisions(rf, schema)
            for _, d, _ in native:
                nat.write(json.dumps({"seed": seed, **d}) + "\n")
            for d in align(native, view):
                thr.write(json.dumps({"seed": seed, **d}) + "\n")
    return list(both), single


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    ap.add_argument("rows", type=Path, help="folder of n_<seed>.jsonl and r_<seed>.jsonl")
    ap.add_argument("out", type=Path)
    ap.add_argument("--native-results", type=Path, help="episode rows to copy to out/native/")
    ap.add_argument("--view-results", type=Path, help="episode rows to copy to out/view/")
    args = ap.parse_args()
    seeds, single = convert(args.rows, args.out)
    for arm, src in (("native", args.native_results), ("view", args.view_results)):
        if src is not None:
            shutil.copyfile(src, args.out / arm / "results.jsonl")
    print(f"{len(seeds)} seed(s) written to {args.out}")
    if single:
        print(f"left out, one file only: {', '.join(single)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
