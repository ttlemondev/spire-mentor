"""The fidelity card of an adapter entry, from two dumps of the same seeds.

    just bench-fidelity-card native/ view/ --conformance report.json   # from sts2-pycli/

An adapter plays in its own engine, loaded from the observation. Its card
says what that costs: the agent natively against the agent through the view,
on the same seeds (``../spire-bench/ADAPTER-GUIDE.md``, section 2). This
script needs the standard library only, so an author can run it anywhere.

A dump is a ``.jsonl`` file, or a folder of them read in name order. It holds
two kinds of row:

- an **episode row**, one per seed: ``{"seed": ..., "won": true}``. An
  episode that did not finish has ``"error": "<reason>"`` instead of a
  result.
- a **decision row**, in the order played: ``{"seed": ..., "act": 1,
  "floor": 3, "kind": "combat_play", "input": {...}}``. ``input`` is what the
  agent read, as an object keyed by feature. The through-view dump may add
  ``"desync": true`` or ``false`` where the adapter checked its one-step
  prediction (guide 2.4).

Decision rows are optional, and so is every line of the card that needs
them: a line with nothing behind it reads "not measured", never 0.

The seed set is the denominator. A seed the through-view dump has no result
for is a failure, not a pair to leave out.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from spire_bench.scoring import mcnemar_exact, wilson

#: The most seeds a card someone else wrote may hold: checking it costs time
#: with its counts, and a gateway checks what any registered agent sends. A
#: season's entry is a few thousand episodes.
MAX_SEEDS = 100_000
#: The budget (decided 2026-12-07), for a season that commits to none.
DEFAULT_BUDGET = 0.01
#: Seeds a card needs to see a 3-point loss (paired, vanilla seed, 80% power).
MIN_SEEDS = 1600
NEVER_STARTED = "never started"
NO_RESULT = "no result"
#: First differences that are not a feature of the input.
OTHER_DECISION = "(another decision)"
RUN_ENDS = "(one run ends)"
FAILED = "(episode failed)"


class FidelityError(ValueError):
    """A dump the card cannot be read from."""


def read_dump(path: str | Path) -> Iterator[dict[str, Any]]:
    """Every row of a dump, in order."""
    p = Path(path)
    if not p.exists():
        raise FidelityError(f"{p} does not exist")
    files = sorted(p.glob("*.jsonl")) if p.is_dir() else [p]
    if not files:
        raise FidelityError(f"{p} holds no .jsonl file")
    for f in files:
        with open(f, encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as e:
                    raise FidelityError(f"{f}:{n}: not JSON ({e.msg})") from e
                if not isinstance(row, dict) or "seed" not in row:
                    raise FidelityError(f"{f}:{n}: a row without a seed")
                yield row


def _key(row: dict[str, Any]) -> list[Any]:
    return [row.get("act"), row.get("floor"), row.get("kind")]


def _plain(node: Any) -> Any:
    """``node`` with each number written one way: two arms that serialize in
    different languages may write the same value as ``1``, ``1.0`` or
    ``true``, and that is no difference in what the agent read."""
    if isinstance(node, dict):
        return {str(k): _plain(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_plain(v) for v in node]
    if isinstance(node, bool) or (isinstance(node, float) and node.is_integer()):
        return int(node)
    return node


def _digest(row: dict[str, Any]) -> bytes:
    text = json.dumps([_key(row), _plain(row["input"])], sort_keys=True, separators=(",", ":"))
    return hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest()


@dataclass
class Arm:
    """One dump, read once: each seed's result, and a digest of every
    decision's input, so a dump of any size fits in memory."""

    path: Path
    #: seed -> True (won), False (lost) or the reason it did not finish.
    results: dict[str, bool | str] = field(default_factory=dict)
    digests: dict[str, list[bytes]] = field(default_factory=dict)
    checked: int = 0
    desyncs: int = 0

    @classmethod
    def read(cls, path: str | Path) -> Arm:
        arm = cls(Path(path))
        for row in read_dump(path):
            seed = str(row["seed"])
            if "input" in row:
                arm.digests.setdefault(seed, []).append(_digest(row))
                if isinstance(row.get("desync"), bool):
                    arm.checked += 1
                    arm.desyncs += row["desync"]
                continue
            if seed in arm.results:
                raise FidelityError(f"{arm.path}: two results for seed {seed}")
            if row.get("error"):
                arm.results[seed] = str(row["error"])
            elif isinstance(row.get("won"), bool):
                arm.results[seed] = row["won"]
            else:
                raise FidelityError(f"{arm.path}: seed {seed} has neither a result nor an error")
        return arm

    def result(self, seed: str) -> bool | str:
        """Won, lost, or why there is no result."""
        if seed in self.results:
            return self.results[seed]
        return NO_RESULT if seed in self.digests else NEVER_STARTED

    def rows_at(self, wanted: dict[str, int]) -> dict[str, dict[str, Any] | None]:
        """The decision row at ``wanted[seed]`` for each seed (a second pass
        over the dump), or None where the run has no such decision."""
        out: dict[str, dict[str, Any] | None] = dict.fromkeys(wanted)
        seen: Counter[str] = Counter()
        for row in read_dump(self.path):
            seed = str(row["seed"])
            if "input" not in row or seed not in wanted:
                continue
            if seen[seed] == wanted[seed]:
                out[seed] = row
            seen[seed] += 1
        return out


def _flat(node: Any, path: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(node, dict) and node:
        for key, value in node.items():
            out.update(_flat(value, f"{path}.{key}" if path else str(key)))
    elif isinstance(node, list) and node:
        for i, value in enumerate(node):
            out.update(_flat(value, f"{path}[{i}]"))
    else:
        out[path] = node
    return out


def first_feature(native: dict[str, Any] | None, view: dict[str, Any] | None) -> str:
    """The feature the two decisions' inputs first differ in: the path into
    ``input`` with list positions left out, so ``hand[2].cost`` and
    ``hand[0].cost`` count as one feature."""
    if native is None or view is None:
        return RUN_ENDS
    if _key(native) != _key(view):
        return OTHER_DECISION
    a, b = _flat(_plain(native["input"])), _flat(_plain(view["input"]))
    absent = object()
    for path in [*a, *(p for p in b if p not in a)]:
        if a.get(path, absent) != b.get(path, absent):
            return re.sub(r"\[\d+\]", "[]", path) or "(input)"
    return "(input)"  # equal once flattened: an empty list against an empty object


def _first_differences(native: Arm, view: Arm, seeds: list[str]) -> dict[str, Any] | None:
    """Guide 2.2 over the seeds both dumps have decision rows for."""
    both = [s for s in seeds if s in native.digests and s in view.digests]
    if not both:
        return None
    at: dict[str, int] = {}
    features: Counter[str] = Counter()
    identical = 0
    for seed in both:
        a, b = native.digests[seed], view.digests[seed]
        i = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), None)
        failed = isinstance(view.result(seed), str)
        if i is not None:
            at[seed] = i
        elif failed:
            features[FAILED] += 1
        elif len(a) != len(b):
            at[seed] = min(len(a), len(b))
        else:
            identical += 1
    native_rows, view_rows = native.rows_at(at), view.rows_at(at)
    floors = []
    for seed in at:
        features[first_feature(native_rows[seed], view_rows[seed])] += 1
        row = native_rows[seed] or view_rows[seed]
        if row is not None and isinstance(row.get("floor"), int):
            floors.append(row["floor"])
    return {
        "seeds": len(both),
        "identical": identical,
        "share": identical / len(both),
        "by_feature": features.most_common(5),
        "features": len(features),
        "mean_floor": sum(floors) / len(floors) if floors else None,
    }


def _one_step(view: Arm, conformance: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Guide 2.4: from conformance reports (``Report.summary()``) when there
    are any, else from the ``desync`` marks of the through-view dump."""
    if conformance:
        steps = sum(int(r["one_step"]["stepped"]) for r in conformance)
        desyncs = sum(int(r["one_step"]["desyncs"]) for r in conformance)
        source = "conformance suite"
    else:
        steps, desyncs, source = view.checked, view.desyncs, "the dump's desync marks"
    if steps == 0:
        return None
    return {
        "steps": steps,
        "desyncs": desyncs,
        "per_1000": 1000 * desyncs / steps,
        "source": source,
    }


def _verdict(
    n: int, failures: int, native_missing: int, budget: float, rng: str
) -> tuple[bool, list[str]]:
    """``(complete, notes)``: whether the card is within the failure budget,
    and what a reader must know to weigh it."""
    notes = []
    if failures / n > budget:
        notes.append(
            f"incomplete: {failures} of {n:,} episodes failed ({100 * failures / n:.1f}%), "
            f"so the bounds are further apart than the budget of {100 * budget:g}%"
        )
    if native_missing / n > budget:
        notes.append(
            f"incomplete: the native arm has no result for {native_missing} of {n:,} seeds "
            f"({100 * native_missing / n:.1f}%), more than the budget of {100 * budget:g}%"
        )
    complete = not notes
    if n < MIN_SEEDS:
        notes.append(f"{n:,} seeds; a card needs {MIN_SEEDS:,} to see a 3-point loss")
    if rng != "vanilla":
        notes.append(f"played on {rng} dice; a card uses the vanilla seed, where pairing is tight")
    return complete, notes


def _rate(won: int, n: int) -> dict[str, Any]:
    return {
        "won": won,
        "finished": n,
        "win_rate": won / n if n else None,
        "wilson_95": list(wilson(won, n)) if n else None,
    }


def card(
    native: Arm,
    view: Arm,
    *,
    seeds: list[str] | None = None,
    budget: float = DEFAULT_BUDGET,
    conformance: list[dict[str, Any]] | None = None,
    rng: str = "vanilla",
) -> dict[str, Any]:
    """The card's lines as data. ``seeds`` is the seed set when the dumps may
    both miss a seed of it; without it, every seed either dump names."""
    if seeds is None:
        names = set(native.results) | set(native.digests) | set(view.results) | set(view.digests)
        seeds = sorted(names)
    else:
        seeds = [str(s) for s in seeds]
        if len(set(seeds)) != len(seeds):
            raise FidelityError("the seed set names a seed twice")
    n = len(seeds)
    if n == 0:
        raise FidelityError("no seeds")
    nat = {s: native.result(s) for s in seeds}
    thr = {s: view.result(s) for s in seeds}
    native_failed = Counter(r for r in nat.values() if isinstance(r, str))
    failed = Counter(r for r in thr.values() if isinstance(r, str))
    failures = sum(failed.values())
    view_won = sum(r is True for r in thr.values())

    pairs = [s for s in seeds if isinstance(nat[s], bool) and isinstance(thr[s], bool)]
    only_view = sum(thr[s] is True and nat[s] is False for s in pairs)
    only_native = sum(nat[s] is True and thr[s] is False for s in pairs)
    both = sum(nat[s] is True and thr[s] is True for s in pairs)
    low, high = view_won / n, (view_won + failures) / n

    native_missing = sum(native_failed.values())
    complete, notes = _verdict(n, failures, native_missing, budget, rng)

    return {
        "seeds": n,
        "rng": rng,
        "budget": budget,
        "complete": complete,
        "notes": notes,
        "native": {**_rate(sum(r is True for r in nat.values()), n - native_missing)},
        "native_failures": dict(native_failed.most_common()),
        "through_view": {
            **_rate(both + only_view, len(pairs)),
            "pairs": len(pairs),
            "only_through_view": only_view,
            "only_native": only_native,
            "gap_points": 100 * (only_view - only_native) / len(pairs) if pairs else None,
            "mcnemar_p": mcnemar_exact(only_view, only_native) if pairs else None,
        },
        "inputs": _first_differences(native, view, seeds),
        "one_step": _one_step(view, conformance or []),
        "failures": {
            "count": failures,
            "rate": failures / n,
            "by_reason": dict(failed.most_common()),
        },
        "bounds": {"failures_as_losses": low, "failures_as_wins": high},
    }


def check_card(c: Any, budget: float | None = None) -> list[str]:
    """What is wrong with a card someone else wrote (``--json``): an empty
    list when its rates, gap, p-value, bounds and verdict follow from the
    counts it carries. ``budget`` is the season's, when the card must use it.

    This checks arithmetic. It says nothing about the runs behind the counts.
    """
    try:
        wrong = _check_card(c, budget)
        lines(c)  # everything a page reads from the card is there
        return wrong
    except (
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        ZeroDivisionError,
        IndexError,
        OverflowError,
    ) as e:
        return [f"not a card this script wrote ({type(e).__name__}: {e})"]


def _label(x: Any, name: str) -> str:
    """A short one-line text: what the author's dumps may put on a page."""
    if not isinstance(x, str) or not 0 < len(x) <= 200 or not x.isprintable():
        raise ValueError(f"{name} is not a short one-line text")
    return x


def _count(x: Any, name: str) -> int:
    if isinstance(x, bool) or not isinstance(x, int) or x < 0:
        raise ValueError(f"{name} is not a count")
    return x


def _check_card(c: Any, budget: float | None) -> list[str]:
    n = _count(c["seeds"], "seeds")
    if n == 0:
        return ["the card has no seeds"]
    if n > MAX_SEEDS:
        return [f"the card has {n} seeds, and a card holds at most {MAX_SEEDS}"]
    nat, thr, fail = c["native"], c["through_view"], c["failures"]
    wrong: list[str] = []

    def same(name: str, got: Any, want: float | None) -> None:
        if want is None:
            ok = got is None
        else:
            number = isinstance(got, (int, float)) and not isinstance(got, bool)
            ok = number and math.isclose(got, want, rel_tol=1e-9, abs_tol=1e-9)
        if not ok:
            wrong.append(f"{name} is {got}, the counts give {want}")

    def rate(name: str, r: dict[str, Any]) -> tuple[int, int]:
        won, done = _count(r["won"], f"{name} won"), _count(r["finished"], f"{name} finished")
        if won > done:
            wrong.append(f"{name}: {won} won of {done} finished")
            return won, done
        same(f"{name} win rate", r["win_rate"], won / done if done else None)
        for got, want in zip(r["wilson_95"] or (None, None), wilson(won, done), strict=True):
            same(f"{name} interval", got, want if done else None)
        return won, done

    _, native_done = rate("native", nat)
    for reason in [*c["native_failures"], *fail["by_reason"]]:
        _label(reason, "a failure's reason")
    rng = _label(c["rng"], "rng")
    native_missing = sum(_count(v, "a native failure") for v in c["native_failures"].values())
    if native_done != n - native_missing:
        wrong.append(f"native: {native_done} finished and {native_missing} failed of {n} seeds")

    paired_won, pairs = rate("through-view", thr)
    only_view = _count(thr["only_through_view"], "only through the view")
    only_native = _count(thr["only_native"], "only natively")
    failures = _count(fail["count"], "failures")
    if _count(thr["pairs"], "pairs") != pairs:
        wrong.append(f"{thr['pairs']} pairs, and {pairs} finished through the view")
    if only_view > paired_won or only_view + only_native > pairs:
        wrong.append("the seeds only one arm won are more than the pairs hold")
    if pairs > min(n - failures, native_done):
        wrong.append(f"{pairs} pairs, more than the seeds both arms finished")
    same(
        "the gap",
        thr["gap_points"],
        100 * (only_view - only_native) / pairs if pairs else None,
    )
    # The exact test costs time with its counts, so only on counts that add
    # up (what does not is already named above): they are at most the seeds.
    if only_view + only_native <= pairs <= n:
        p_value = mcnemar_exact(only_view, only_native) if pairs else None
        same("the p-value", thr["mcnemar_p"], p_value)

    if failures != sum(_count(v, "a failure") for v in fail["by_reason"].values()):
        wrong.append(f"{failures} failures, and the reasons add up to another number")
    if failures > n:
        wrong.append(f"{failures} failures of {n} seeds")
    same("the failure rate", fail["rate"], failures / n)
    low, high = c["bounds"]["failures_as_losses"], c["bounds"]["failures_as_wins"]
    view_won = round(low * n)
    same("the lower bound", low, view_won / n)
    same("the upper bound", high, (view_won + failures) / n)
    # Wins among the pairs are wins; the rest of the wins fell on seeds the
    # native arm has no result for.
    if not paired_won <= view_won <= n - failures:
        wrong.append("the bounds do not fit the through-view wins")

    used = c["budget"]
    if budget is not None and not math.isclose(used, budget):
        wrong.append(f"the card uses a failure budget of {used}, the season commits to {budget}")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used < 1:
        raise ValueError("the failure budget is not a share")
    complete, notes = _verdict(n, failures, native_missing, used, rng)
    if c["complete"] is not complete:
        wrong.append(f"the card says complete: {c['complete']}, the counts say {complete}")
    if c["notes"] != notes:
        wrong.append("the card's notes are not the ones its counts give")

    step = c["one_step"]
    if step:
        steps, desyncs = _count(step["steps"], "steps"), _count(step["desyncs"], "desyncs")
        _label(step["source"], "the one-step source")
        if steps == 0 or desyncs > steps:
            wrong.append(f"one step: {desyncs} desyncs in {steps} steps")
        else:
            same("the desync rate", step["per_1000"], 1000 * desyncs / steps)
    inputs = c["inputs"]
    if inputs:
        seen, identical = (
            _count(inputs["seeds"], "seeds with inputs"),
            _count(inputs["identical"], "identical runs"),
        )
        named = sum(
            _count(k, "a feature count")
            for name, k in inputs["by_feature"]
            if _label(name, "a feature")
        )
        if _count(inputs["features"], "features") < len(inputs["by_feature"]):
            wrong.append("more features listed than the card counts")
        floor = inputs["mean_floor"]
        if floor is not None and (isinstance(floor, bool) or not isinstance(floor, (int, float))):
            raise ValueError("the mean floor is not a number")
        if seen == 0 or seen > n or identical + named > seen:
            wrong.append("identical runs and first differences are more than the seeds dumped")
        else:
            same("the identical share", inputs["share"], identical / seen)
    return wrong


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%"


def _p(p: float) -> str:
    return "p < 0.001" if p < 0.001 else f"p = {p:.3f}" if p < 0.1 else f"p = {p:.2f}"


def lines(c: dict[str, Any]) -> list[tuple[str, str]]:
    """The card's seven lines as ``(name, value)``, a feature name in backticks."""
    missing = "not measured"
    nat, thr, inputs, step, fail = (
        c["native"],
        c["through_view"],
        c["inputs"],
        c["one_step"],
        c["failures"],
    )

    def rate(r: dict[str, Any]) -> str:
        if not r["finished"]:
            return missing
        lo, hi = r["wilson_95"]
        return (
            f"{_pct(r['win_rate'])} ({_pct(lo)} to {_pct(hi)}), {r['won']:,} of {r['finished']:,}"
        )

    paired = missing
    if thr["pairs"]:
        paired = (
            f"{rate(thr)}; won only through the view {thr['only_through_view']:,}, "
            f"only natively {thr['only_native']:,}; gap {thr['gap_points']:+.1f} points; "
            f"exact McNemar {_p(thr['mcnemar_p'])}"
        )
    identical = first = missing
    if inputs:
        identical = (
            f"{inputs['identical']:,} of {inputs['seeds']:,} seeds with dumped inputs "
            f"({_pct(inputs['share'])})"
        )
        first = "none: every run is identical"
        if inputs["by_feature"]:
            first = ", ".join(f"`{name}` {count:,}" for name, count in inputs["by_feature"])
            if inputs["features"] > len(inputs["by_feature"]):
                first += f" (top {len(inputs['by_feature'])} of {inputs['features']})"
            if inputs["mean_floor"] is not None:
                first += f"; mean floor {inputs['mean_floor']:.1f}"
    desync = missing
    if step:
        desync = (
            f"{step['per_1000']:.1f} per 1,000 decisions "
            f"({step['desyncs']:,} of {step['steps']:,}, {step['source']})"
        )
    reasons = ", ".join(f"{why} {count:,}" for why, count in fail["by_reason"].items())
    failure = f"{_pct(fail['rate'])} ({fail['count']:,} of {c['seeds']:,})" + (
        f": {reasons}" if reasons else ""
    )
    bounds = (
        f"{_pct(c['bounds']['failures_as_losses'])} with failures as losses, "
        f"{_pct(c['bounds']['failures_as_wins'])} as wins"
    )
    return [
        ("Native win rate", rate(nat)),
        ("Through-view win rate, same seeds", paired),
        ("Identical runs", identical),
        ("First difference", first),
        ("One-step desync rate", desync),
        ("Failure rate", failure),
        ("Bounds", bounds),
    ]


def remarks(c: dict[str, Any]) -> list[str]:
    """The sentences under the card's table: the native arm's missing seeds,
    then its notes."""
    out = []
    if c["native_failures"]:
        why = ", ".join(f"{k} {v:,}" for k, v in c["native_failures"].items())
        out.append(f"The native arm has no result for some seeds ({why}); they are in no pair.")
    return out + [f"{note[0].upper()}{note[1:]}." for note in c["notes"]]


def render(c: dict[str, Any], title: str = "Fidelity card") -> str:
    """The card as Markdown."""
    dice = "the vanilla seed" if c["rng"] == "vanilla" else f"{c['rng']} dice"
    out = [
        f"# {title}",
        "",
        f"{c['seeds']:,} seeds, {dice}, failure budget {100 * c['budget']:g}%. "
        + ("Complete." if c["complete"] else "**Incomplete.**"),
        "",
        "| Line | Value |",
        "|---|---|",
        *(f"| {name} | {value} |" for name, value in lines(c)),
    ]
    rest = remarks(c)
    if c["native_failures"]:
        out += ["", rest.pop(0)]
    if rest:
        out += ["", *(f"- {note}" for note in rest)]
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="The fidelity card of a Spire Bench adapter.")
    ap.add_argument("native", help="the native dump: a .jsonl file or a folder of them")
    ap.add_argument("view", help="the through-view dump of the same seeds")
    ap.add_argument("--seeds", help="the seed set, one seed a line (default: every seed dumped)")
    ap.add_argument(
        "--conformance",
        action="append",
        default=[],
        help="a conformance report (Report.summary() as JSON) for the one-step line; repeatable",
    )
    ap.add_argument("--commitment", help="the season's commitment.json, for its failure budget")
    ap.add_argument("--failure-budget", type=float, default=None)
    ap.add_argument("--rng", default="vanilla", help="the dice both arms played: vanilla or keyed")
    ap.add_argument("--title", default="Fidelity card")
    ap.add_argument("--json", dest="json_out", help="also write the card's numbers here")
    args = ap.parse_args()

    budget = args.failure_budget
    if budget is None and args.commitment:
        committed = json.loads(Path(args.commitment).read_text(encoding="utf-8"))
        budget = committed.get("failure_budget")
    seeds = None
    if args.seeds:
        text = Path(args.seeds).read_text(encoding="utf-8")
        seeds = [line.strip() for line in text.splitlines() if line.strip()]
    reports = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.conformance]
    try:
        result = card(
            Arm.read(args.native),
            Arm.read(args.view),
            seeds=seeds,
            budget=DEFAULT_BUDGET if budget is None else float(budget),
            conformance=reports,
            rng=args.rng,
        )
    except FidelityError as e:
        raise SystemExit(str(e)) from e
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(render(result, args.title), end="")
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
