"""What the e2e net is fed natively vs from recorded real-DLL runs, at every
decision, bucketed.

For each recording in a corpus (:mod:`record_corpus`), the native engine
plays the same game seed (``play_trace``, the e2e net) and the recording is
replayed through the real side's pipeline with no game (:mod:`replay_corpus`),
both dumping every policy row the net is fed (``STS2_E2E_ROW_DUMP``) and the
net's greedy class after it. The two row streams are walked in step:

- a decision where the rows differ adds one count to a bucket per differing
  thing, keyed by (decision type, section, field), e.g. ``(1, RELIC, R_CTR)``
  or ``(21, DECK, +FEED)`` for a token one side has and the other lacks;
- the walk goes on past such a decision as long as both sides pick the same
  class (same tokens), since then both play on into the same game; it stops
  at the first decision where they pick differently ("split").

Tokens are matched by (section, main id), not by position: the net has no
positional embedding, and one extra deck card shifts every position after it.

Usage::

    STS2_GAME_VERSION=v0.111.0 PYTHONPATH=python .venv/bin/python \\
        python/corpus_compare.py <corpus dir> --out <dir> [--workers 8] [--limit N]

Writes ``<out>/seeds.jsonl`` (one line per run) and ``<out>/buckets.tsv``
(bucket, decisions, runs, first example), largest first.
"""

from __future__ import annotations

import argparse
import collections
import glob
import gzip
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
SCHEMA = REPO / "sts2-rs/crates/sts2-e2e/src/schema.rs"
PLAY_TRACE = REPO / "sts2-rs/target/release/examples/play_trace"
# The net the recording side plays (Instinct's), so both sides run one net.
WEIGHTS = REPO / "sts2-pycli" / __import__("realgame_instinct").WEIGHTS_RELPATH


def _names(const: str) -> list[str]:
    src = SCHEMA.read_text(encoding="utf-8")
    m = re.search(rf"pub const {const}: \[&str; [A-Z_0-9]+\] = \[(.*?)\];", src, re.S)
    assert m, const
    return re.findall(r'"([^"]+)"', m.group(1))


CAT = _names("SCTX_SLOTS") + _names("X_CAT")
CONT = _names("SCTX_CONT") + _names("X_CONT")
SEC = _names("SECTIONS")
IM = CAT.index("X_ID_MAIN")


def _vocab(game_version: str) -> dict[int, str]:
    tag = game_version.removeprefix("v").replace(".", "")[:4]
    p = REPO / f"sts2-rs/crates/sts2-e2e/data/vocab_v{tag}.tsv"
    out: dict[int, str] = {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            f = line.split("\t")
            if len(f) >= 3 and f[0].isdigit():
                out[int(f[0])] = f[2]
    return out


def load_rows(path: str) -> list[dict[str, Any]]:
    """Rows with the greedy class that followed each (``pick``, or None)."""
    rows: list[dict[str, Any]] = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if "pick" in r:
                if rows and rows[-1].get("pick") is None:
                    rows[-1]["pick"] = r["pick"]
                continue
            r["pick"] = None
            rows.append(r)
    return rows


def _key(t: list) -> str:
    return json.dumps(t, separators=(",", ":"))


def picked(row: dict[str, Any]) -> str | None:
    """The tokens of the class the net picked (comparable across sides)."""
    p = row.get("pick")
    if p is None or p >= len(row["cls_tok"]):
        return None
    c = row["cls_tok"][p]
    toks = row["toks"]
    # By identity (section, main id), not value: a card whose cost differs
    # between the sides is still the same card played.
    ident = [(toks[i][0], toks[i][2][IM]) for i in (c if isinstance(c, list) else [c])]
    return _key(sorted(ident))


def same_input(a: dict[str, Any], b: dict[str, Any]) -> bool:
    ka, kb = sorted(map(_key, a["toks"])), sorted(map(_key, b["toks"]))
    return (
        ka == kb and a["cls_kind"] == b["cls_kind"] and picked_class_keys(a) == picked_class_keys(b)
    )


def picked_class_keys(row: dict[str, Any]) -> list[str]:
    toks = row["toks"]
    return [_key([toks[i] for i in c] if isinstance(c, list) else toks[c]) for c in row["cls_tok"]]


def buckets(a: dict[str, Any], b: dict[str, Any], voc: dict[int, str]) -> set[tuple]:
    """What differs between two rows of one decision, as bucket keys."""
    dt = a["dtype"]
    if b["dtype"] != dt:
        # Not the same decision: the two games put their screens in another order.
        return {(dt, "DTYPE", f"real {b['dtype']}")}
    out: set[tuple] = set()
    by_a: dict[tuple, list] = collections.defaultdict(list)
    by_b: dict[tuple, list] = collections.defaultdict(list)
    for t in a["toks"]:
        by_a[t[0], t[2][IM]].append(t)
    for t in b["toks"]:
        by_b[t[0], t[2][IM]].append(t)
    for k in set(by_a) | set(by_b):
        xa = sorted(by_a.get(k, []), key=_key)
        xb = sorted(by_b.get(k, []), key=_key)
        sec, name = SEC[k[0]], voc.get(k[1], str(k[1]))
        for x, y in zip(xa, xb, strict=False):
            if x == y:
                continue
            for i, (u, v) in enumerate(zip(x[2], y[2], strict=True)):
                if u != v:
                    out.add((dt, sec, CAT[i]))
            for i, (u, v) in enumerate(zip(x[3], y[3], strict=True)):
                if u != v:
                    out.add((dt, sec, CONT[i]))
            if x[1] != y[1]:
                out.add((dt, sec, "flags"))
        if len(xa) > len(xb):
            out.add((dt, sec, f"native+{name}"))
        elif len(xb) > len(xa):
            out.add((dt, sec, f"real+{name}"))
    if not out and a["cls_kind"] != b["cls_kind"]:
        out.add((dt, "CLASSES", "cls_kind"))
    if not out and picked_class_keys(a) != picked_class_keys(b):
        out.add((dt, "CLASSES", "cls_tok"))
    return out


def walk(native: list[dict], real: list[dict], voc: dict[int, str]) -> dict[str, Any]:
    """Walk both row streams in step; see the module docstring."""
    found: list[dict[str, Any]] = []
    i = j = 0
    split = None
    while i < len(native) and j < len(real):
        a, b = native[i], real[j]
        if not same_input(a, b):
            # The real side also dumps MAP rows no decision used (the route the
            # map screen draws): skip ahead to the one that matches.
            k = j
            while k < len(real) and real[k]["dtype"] == 9 and not same_input(a, real[k]):
                k += 1
            if k < len(real) and k > j and same_input(a, real[k]):
                j = k
                continue
            bs = buckets(a, b, voc)
            if bs:
                found.append(
                    {
                        "floor": a["floor"],
                        "dtype": a["dtype"],
                        "turn": a["turn"],
                        "buckets": sorted(bs),
                    }
                )
        pa, pb = picked(a), picked(b)
        if pa != pb:
            split = {"floor": a["floor"], "dtype": a["dtype"], "turn": a["turn"], "row": i}
            break
        i += 1
        j += 1
    return {
        "decisions": i,
        "diffs": found,
        "split": split,
        "native_rows": len(native),
        "real_rows": len(real),
    }


def compare_one(rec: str, voc: dict[int, str], weights: str) -> dict[str, Any]:
    from replay_corpus import replay_one

    meta = json.loads(gzip.open(rec, "rt", encoding="utf-8").readline())["meta"]
    seed = meta["seed"]
    with tempfile.TemporaryDirectory(prefix="corpus_cmp") as tmp:
        n_rows, r_rows = f"{tmp}/n.jsonl", f"{tmp}/r.jsonl"
        env = os.environ | {"STS2_E2E_ROW_DUMP": n_rows, "STS2_E2E_CHARACTER": meta["character"]}
        native = subprocess.run(
            [str(PLAY_TRACE), weights, str(seed), "1", "1"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            check=False,
        )
        # A native side that never ran compares as "no differences": fail it.
        if native.returncode != 0 or not os.path.exists(n_rows):
            tail = (native.stderr or "").strip().splitlines()[-3:]
            raise RuntimeError(
                f"play_trace failed on seed {seed} (exit {native.returncode}): {tail}"
            )
        os.environ["STS2_E2E_ROW_DUMP"] = r_rows
        try:
            rep = replay_one(rec, _instinct(meta), _ppo())
        finally:
            del os.environ["STS2_E2E_ROW_DUMP"]
        native_rows = load_rows(n_rows)
        if not native_rows:
            raise RuntimeError(f"play_trace wrote no rows for seed {seed}")
        out = walk(native_rows, load_rows(r_rows), voc)
    return {"seed": seed, "replay_whole": rep["whole"], "replay_error": rep["error"]} | out


_INSTINCT: Any = None
_PPO: Any = None


def _instinct(meta: dict[str, Any]) -> Any:
    global _INSTINCT
    if _INSTINCT is None:
        from bench_agents.instinct_policy import InstinctPolicy

        _INSTINCT = InstinctPolicy(meta["character"], meta["ascension"], meta["game_version"])
    return _INSTINCT


def _ppo() -> Any:
    global _PPO
    if _PPO is None:
        from realgame_ppo import PpoPolicyCache

        _PPO = PpoPolicyCache(None)
    return _PPO


def _worker(args: argparse.Namespace, files: list[str]) -> None:
    out = Path(args.out)
    done = set()
    part = out / f"seeds.{args.worker}.jsonl"
    if part.exists():
        done = {
            json.loads(line)["seed"]
            for line in part.read_text(encoding="utf-8").splitlines()
            if line
        }
    voc = _vocab(os.environ.get("STS2_GAME_VERSION", "v0.111.0"))
    with open(part, "a", encoding="utf-8") as fh:
        for f in files:
            if int(Path(f).name.split(".")[0]) in done:
                continue
            try:
                row = compare_one(f, voc, args.weights)
            except RuntimeError as exc:  # a native side that did not run
                row = {"seed": int(Path(f).name.split(".")[0]), "error": str(exc)}
            fh.write(json.dumps(row) + "\n")
            fh.flush()


def report(out: Path) -> None:
    runs = [
        json.loads(x)
        for p in sorted(out.glob("seeds.*.jsonl"))
        for x in p.read_text(encoding="utf-8").splitlines()
        if x
    ]
    failed = [r for r in runs if "error" in r]
    runs = [r for r in runs if "error" not in r]
    count: collections.Counter[tuple] = collections.Counter()
    seeds: dict[tuple, set] = collections.defaultdict(set)
    first: dict[tuple, str] = {}
    for r in runs:
        for d in r["diffs"]:
            for b in map(tuple, d["buckets"]):
                count[b] += 1
                seeds[b].add(r["seed"])
                first.setdefault(b, f"{r['seed']} floor {d['floor']} turn {d['turn']}")
    with open(out / "buckets.tsv", "w", encoding="utf-8") as fh:
        fh.write("dtype\tsection\tfield\tdecisions\truns\tfirst\n")
        for b, n in count.most_common():
            fh.write(f"{b[0]}\t{b[1]}\t{b[2]}\t{n}\t{len(seeds[b])}\t{first[b]}\n")
    # A replay that stopped early compared only its prefix: it is not clean.
    stopped = [r for r in runs if r.get("replay_whole") is False]
    full = [r for r in runs if r.get("replay_whole") is not False]
    clean = sum(1 for r in full if not r["diffs"])
    whole = sum(1 for r in full if r["split"] is None)
    print(
        f"{len(runs)} runs: {clean} with no input difference, {whole} with no split; {len(count)} buckets"
    )
    if stopped:
        print(
            f"{len(stopped)} replays STOPPED EARLY (compared a prefix only), "
            f"e.g. {stopped[0]['seed']}: {stopped[0].get('replay_error')}"
        )
    if failed:
        print(
            f"{len(failed)} runs FAILED (no native side), e.g. {failed[0]['seed']}: {failed[0]['error']}"
        )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("corpus")
    ap.add_argument("--out", required=True)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--weights", default=str(WEIGHTS))
    ap.add_argument("--worker", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    files = sorted(glob.glob(os.path.join(args.corpus, "*.jsonl.gz")))[: args.limit]
    if args.worker is not None:
        _worker(args, files[args.worker :: args.workers])
        return
    procs = [
        subprocess.Popen(
            [sys.executable, __file__, *sys.argv[1:], "--worker", str(w)],
            stdout=open(out / f"worker{w}.log", "a", encoding="utf-8"),
            stderr=subprocess.STDOUT,
        )
        for w in range(args.workers)
    ]
    for p in procs:
        p.wait()
    report(out)


if __name__ == "__main__":
    main()
