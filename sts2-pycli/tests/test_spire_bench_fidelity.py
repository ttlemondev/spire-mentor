"""Spire Bench: the fidelity card of an adapter entry (``spire_bench.fidelity``).

No game process: every dump is written here.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from spire_bench import fidelity
from spire_bench.conformance import Difference, Report
from spire_bench.fidelity import Arm, FidelityError, card, render
from spire_bench.scoring import mcnemar_exact
from spire_bench.season import SeasonError, make_commitment

LIMITS = {"decision_deadline": 600.0, "run_deadline": 3600.0, "max_invalid": 20}


def dump(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def outcomes(tmp_path: Path, name: str, wins: Sequence[bool | str]) -> Arm:
    """A dump of results only: seed i won, lost, or failed for a reason."""
    rows: list[dict[str, Any]] = [
        {"seed": i, "error": w} if isinstance(w, str) else {"seed": i, "won": w}
        for i, w in enumerate(wins)
    ]
    return Arm.read(dump(tmp_path / f"{name}.jsonl", rows))


def decision(seed: int, floor: int, kind: str, **inputs: Any) -> dict[str, Any]:
    return {"seed": seed, "act": 1, "floor": floor, "kind": kind, "input": inputs}


def test_the_exact_mcnemar_test_gives_the_plans_p_values():
    assert mcnemar_exact(69, 114) == pytest.approx(0.00109, abs=1e-5)
    assert mcnemar_exact(122, 146) == pytest.approx(0.16, abs=0.005)
    assert mcnemar_exact(39, 47) == pytest.approx(0.45, abs=0.005)
    assert mcnemar_exact(5, 5) == pytest.approx(1.0)
    assert mcnemar_exact(0, 0) == pytest.approx(1.0)
    assert mcnemar_exact(114, 69) == mcnemar_exact(69, 114)


def test_the_exact_test_is_the_binomial_tail_term_by_term():
    # It builds each term from the one before; math.comb is the definition.
    for b, c in [(0, 0), (0, 7), (1, 1), (39, 47), (69, 114), (800, 800), (2999, 1)]:
        n = b + c
        tail = sum(math.comb(n, i) for i in range(min(b, c) + 1))
        assert mcnemar_exact(b, c) == min(1.0, 2 * tail / 2**n), (b, c)


def test_the_card_pairs_the_two_arms_on_the_same_seeds(tmp_path):
    # The plan's Regent row: of 1,000 seeds, 69 won only through the view
    # and 114 only natively.
    native = [True] * 600 + [False] * 69 + [True] * 114 + [False] * 217
    view = [True] * 600 + [True] * 69 + [False] * 114 + [False] * 217
    c = card(outcomes(tmp_path, "native", native), outcomes(tmp_path, "view", view))
    assert c["seeds"] == 1000
    assert c["native"]["won"] == 714 and c["native"]["win_rate"] == pytest.approx(0.714)
    thr = c["through_view"]
    assert (thr["pairs"], thr["only_through_view"], thr["only_native"]) == (1000, 69, 114)
    assert thr["gap_points"] == pytest.approx(-4.5)
    assert thr["mcnemar_p"] == pytest.approx(0.001, abs=0.0002)
    assert c["complete"]
    # 1,000 seeds are fewer than a card needs, and the card says so.
    assert any("1,600" in note for note in c["notes"])
    text = render(c)
    assert "won only through the view 69, only natively 114; gap -4.5 points" in text
    assert "exact McNemar p = 0.001" in text
    # Plain ASCII: a redirect on Windows writes the card as cp1252.
    assert text.isascii()


def test_failures_set_the_bounds_and_the_budget_decides_whether_the_card_says_anything(tmp_path):
    # The plan's example: 82 failures in 1,000 give bounds of 67.6% and 75.8%.
    view = [True] * 676 + ["timeout"] * 60 + ["desync"] * 22 + [False] * 242
    native = outcomes(tmp_path, "native", [True] * 760 + [False] * 240)
    c = card(native, outcomes(tmp_path, "view", view))
    assert c["bounds"] == {"failures_as_losses": 0.676, "failures_as_wins": 0.758}
    assert c["failures"] == {
        "count": 82,
        "rate": 0.082,
        "by_reason": {"timeout": 60, "desync": 22},
    }
    assert not c["complete"]
    assert c["notes"][0].startswith("incomplete: 82 of 1,000 episodes failed (8.2%)")
    # A failed episode is in no pair, and the card says how many pairs it has.
    assert c["through_view"]["pairs"] == 918
    assert "**Incomplete.**" in render(c)
    assert "timeout 60, desync 22" in render(c)

    assert card(native, outcomes(tmp_path, "view", view), budget=0.1)["complete"]


def test_a_seed_the_through_view_dump_lacks_is_a_failure_not_a_dropped_pair(tmp_path):
    native = outcomes(tmp_path, "native", [True, True, False, True])
    view = Arm.read(
        dump(
            tmp_path / "view.jsonl",
            [
                {"seed": 0, "won": True},
                # Seed 1 was refused at the start; seed 2 played and has no result.
                decision(2, 1, "map", hp=80),
                {"seed": 3, "won": False},
            ],
        )
    )
    c = card(native, view)
    assert c["seeds"] == 4
    assert c["failures"]["by_reason"] == {"never started": 1, "no result": 1}
    assert c["bounds"] == {"failures_as_losses": 0.25, "failures_as_wins": 0.75}
    assert c["through_view"]["pairs"] == 2

    # A named seed set counts a seed neither dump has.
    c = card(native, view, seeds=["0", "1", "2", "3", "4"])
    assert c["failures"]["count"] == 3
    assert c["native_failures"] == {"never started": 1}
    with pytest.raises(FidelityError, match="twice"):
        card(native, view, seeds=["0", "0"])


def test_a_dump_with_two_results_for_a_seed_is_refused(tmp_path):
    path = dump(tmp_path / "d.jsonl", [{"seed": 1, "won": True}, {"seed": 1, "won": False}])
    with pytest.raises(FidelityError, match="two results for seed 1"):
        Arm.read(path)
    with pytest.raises(FidelityError, match="neither a result nor an error"):
        Arm.read(dump(tmp_path / "e.jsonl", [{"seed": 1}]))
    with pytest.raises(FidelityError, match="does not exist"):
        Arm.read(tmp_path / "nothing")
    (tmp_path / "empty").mkdir()
    with pytest.raises(FidelityError, match=r"no \.jsonl"):
        Arm.read(tmp_path / "empty")
    (tmp_path / "cut.jsonl").write_text(
        '{"seed": 1, "won": true}\n{"seed": 2, "wo', encoding="utf-8"
    )
    with pytest.raises(FidelityError, match=r"cut\.jsonl:2: not JSON"):
        Arm.read(tmp_path / "cut.jsonl")


def test_the_first_differing_input_is_found_per_seed_and_counted_by_feature(tmp_path):
    def run(seed: int) -> list[dict[str, Any]]:
        return [
            decision(seed, 1, "map", hp=80, relics=["a"]),
            decision(seed, 2, "combat_play", hp=80, hand=[{"id": "x", "cost": 1}] * 2),
            decision(seed, 2, "combat_play", hp=74, hand=[{"id": "x", "cost": 1}]),
            {"seed": seed, "won": True},
        ]

    native = [row for seed in range(6) for row in run(seed)]
    view = [row for seed in range(6) for row in run(seed)]

    def at(seed: int, i: int) -> dict[str, Any]:
        return view[4 * seed + i]

    # Seed 1: a card's cost differs at the second decision. What differs
    # after it is a consequence and is not counted.
    at(1, 1)["input"] = {"hp": 80, "hand": [{"id": "x", "cost": 1}, {"id": "x", "cost": 0}]}
    at(1, 2)["input"]["hp"] = 1
    # Seed 2: the same feature at another position, and a later one too.
    at(2, 1)["input"] = {"hp": 81, "hand": [{"id": "x", "cost": 2}, {"id": "x", "cost": 1}]}
    # Seed 3: the through-view run is at another decision.
    at(3, 1)["kind"] = "card_select"
    # Seed 4: the through-view run has a decision less.
    view.remove(at(4, 2))
    # Seed 5: the through-view episode failed after an identical start.
    view.remove(at(5, 2))
    view = [r for r in view if r != {"seed": 5, "won": True}] + [{"seed": 5, "error": "timeout"}]

    # A dump may be a folder; its files are read in name order.
    folder = tmp_path / "view"
    folder.mkdir()
    dump(folder / "a.jsonl", view[:7])
    dump(folder / "b.jsonl", view[7:])
    c = card(Arm.read(dump(tmp_path / "native.jsonl", native)), Arm.read(folder))

    inputs = c["inputs"]
    assert (inputs["seeds"], inputs["identical"]) == (6, 1)
    assert dict(inputs["by_feature"]) == {
        "hand[].cost": 1,
        "hp": 1,
        fidelity.OTHER_DECISION: 1,
        fidelity.RUN_ENDS: 1,
        fidelity.FAILED: 1,
    }
    assert inputs["mean_floor"] == pytest.approx(2.0)
    assert "1 of 6 seeds with dumped inputs (16.7%)" in render(c)


def test_a_number_written_another_way_is_no_difference(tmp_path):
    # Two arms that serialize in different languages: 1, 1.0 and true are one
    # value to the agent. 1.5 against 1 is not.
    native = [decision(s, 1, "map", hp=80, flag=1, stats=[1, 2.0]) for s in (0, 1)]
    view = [
        decision(0, 1, "map", hp=80.0, flag=True, stats=[1.0, 2]),
        decision(1, 1, "map", hp=80.0, flag=True, stats=[1.5, 2]),
    ]
    ends = [{"seed": s, "won": True} for s in (0, 1)]
    c = card(
        Arm.read(dump(tmp_path / "native.jsonl", native + ends)),
        Arm.read(dump(tmp_path / "view.jsonl", view + ends)),
    )
    assert (c["inputs"]["identical"], c["inputs"]["by_feature"]) == (1, [("stats[]", 1)])


def test_a_line_with_nothing_behind_it_reads_not_measured(tmp_path):
    c = card(outcomes(tmp_path, "native", [True, False]), outcomes(tmp_path, "view", [True, True]))
    assert c["inputs"] is None and c["one_step"] is None
    text = render(c)
    for line in ("Identical runs", "First difference", "One-step desync rate"):
        assert f"| {line} | not measured |" in text
    assert "| Failure rate | 0.0% (0 of 2) |" in text


def test_the_one_step_line_comes_from_conformance_reports_or_the_dumps_marks(tmp_path):
    native = outcomes(tmp_path, "native", [True])
    rows = [{**decision(0, 1, "combat_play", hp=80), "desync": i == 0} for i in range(4)]
    rows += [decision(0, 2, "map", hp=80), {"seed": 0, "won": True}]  # unmarked: not checked
    view = Arm.read(dump(tmp_path / "view.jsonl", rows))
    assert card(native, view)["one_step"] == {
        "steps": 4,
        "desyncs": 1,
        "per_1000": 250.0,
        "source": "the dump's desync marks",
    }

    # A decision that desyncs in two fields is one desync, as in the suite.
    diffs = [
        Difference(7, "combat_play", "hand[0].cost", 1, 0),
        Difference(7, "combat_play", "energy", 3, 2),
    ]
    reports = [Report(stepped=300, desyncs=diffs).summary(), Report(stepped=200).summary()]
    step = card(native, view, conformance=json.loads(json.dumps(reports)))["one_step"]
    assert (step["steps"], step["desyncs"], step["per_1000"]) == (500, 1, 2.0)
    assert step["source"] == "conformance suite"


def test_a_season_may_commit_to_a_failure_budget():
    commitment, _ = make_commitment(
        "s", "chain", 1000, "v0.111.0", LIMITS, engine="e" * 64, failure_budget=0.01
    )
    assert commitment["failure_budget"] == pytest.approx(0.01)
    # A season that sets none says nothing, so its id is what it was.
    plain, _ = make_commitment("s", "chain", 1000, "v0.111.0", LIMITS, engine="e" * 64)
    assert "failure_budget" not in plain
    for bad in (-0.1, 1.0):
        with pytest.raises(SeasonError, match="failure budget"):
            make_commitment(
                "s", "chain", 1000, "v0.111.0", LIMITS, engine="e" * 64, failure_budget=bad
            )


def test_the_script_prints_the_card_and_fails_on_an_incomplete_one(tmp_path, monkeypatch, capsys):
    native = dump(tmp_path / "native.jsonl", [{"seed": i, "won": True} for i in range(20)])
    view = dump(
        tmp_path / "view.jsonl",
        [{"seed": 0, "error": "timeout"}] + [{"seed": i, "won": i % 2 == 0} for i in range(1, 20)],
    )
    (tmp_path / "commitment.json").write_text('{"failure_budget": 0.05}', encoding="utf-8")
    out = tmp_path / "card.json"

    def run(*args: str) -> int:
        monkeypatch.setattr(sys, "argv", ["fidelity", str(native), str(view), *args])
        return fidelity.main()

    # One failure in 20 is 5%: over the default 1%, within the season's 5%.
    assert run("--json", str(out), "--title", "My adapter") == 1
    printed = capsys.readouterr().out
    assert printed.startswith("# My adapter\n")
    assert "20 seeds, the vanilla seed, failure budget 1%. **Incomplete.**" in printed
    assert json.loads(out.read_text(encoding="utf-8"))["failures"]["count"] == 1

    assert run("--commitment", str(tmp_path / "commitment.json"), "--rng", "keyed") == 0
    printed = capsys.readouterr().out
    assert "20 seeds, keyed dice, failure budget 5%. Complete." in printed
    assert "a card uses the vanilla seed" in printed
    assert run("--failure-budget", "0.01", "--commitment", str(tmp_path / "commitment.json")) == 1
