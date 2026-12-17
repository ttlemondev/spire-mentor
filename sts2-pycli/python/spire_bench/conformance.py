"""The loader conformance suite (``spire-bench/LOADER.md``).

A **loader** turns a referee observation into a full state of some engine, so
an engine-based agent can search or simulate from it. This module checks any
loader against a **recording**: the observations of an episode and the action
taken at each. It needs no game and no particular engine.

Three checks:

* **Round trip.** The loaded state, projected back through the view, equals
  the observation it was loaded from.
* **One step.** The loaded state stepped with the recorded action equals the
  next observation. A step the loader says used hidden state it sampled is
  compared only outside what the hidden-state manifest
  (``spire-bench/hidden-state.json``) calls random, and reported apart.
* **Resample.** Two fill seeds give the same public projection and, somewhere
  in the recording, different hidden state.

    report = check(loader, read_recording("episode.jsonl"))
    print(json.dumps(report.summary(), indent=1))
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

SPIRE_BENCH = Path(__file__).resolve().parents[3] / "spire-bench"
MANIFEST_PATH = SPIRE_BENCH / "hidden-state.json"

# ── the recording ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Step:
    """One decision: what the referee showed and the action that answered it
    (``{"action": ..., "args": {...}}``; None where the recording ends)."""

    observation: dict[str, Any]
    action: dict[str, Any] | None = None


def write_recording(path: str | Path, steps: list[Step]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for step in steps:
            fh.write(json.dumps({"observation": step.observation, "action": step.action}) + "\n")


def read_recording(path: str | Path) -> list[Step]:
    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    return [Step(row["observation"], row.get("action")) for row in rows]


# ── the loader ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Stepped:
    """A stepped state's public view. ``random`` says the step used hidden
    state the loader sampled (a card drawn from an unknown order, a rolled
    enemy move), so a difference from the real game is not a loader bug."""

    view: dict[str, Any]
    random: bool = False


class Loader(Protocol):
    """What the suite needs of a loader. ``state`` and ``carry`` are the
    loader's own; the suite only passes them back.

    A state must stay valid until it is stepped: the suite loads the same
    observation a second time (the resample check) before it steps the first
    state. A state is stepped at most once.
    """

    #: View fields this loader does not rebuild: a top-level name (``"map"``
    #: for a combat-only loader) or a dotted path under one
    #: (``"player.cards_played_this_turn"``). They are left out of every
    #: comparison and named in the report: a loader that omits nothing
    #: conforms in full.
    omits: tuple[str, ...]

    def supports(self, observation: dict[str, Any]) -> bool:
        """Whether this loader loads this kind of decision."""
        ...

    def watch(self, observation: dict[str, Any], carry: Any) -> Any:
        """The carry after a decision the loader does not load. It still sees
        every observation, because a later load may need what this one showed."""
        ...

    def load(self, observation: dict[str, Any], fill_seed: int, carry: Any) -> tuple[Any, Any]:
        """``(state, carry)``: a full state whose public projection is
        ``observation``, with hidden state sampled from ``fill_seed``."""
        ...

    def project(self, state: Any) -> dict[str, Any]:
        """The state's public view, in the view schema."""
        ...

    def hidden(self, state: Any) -> str:
        """A digest of the state's hidden part (draw order, RNG, enemy moves)."""
        ...

    def step(self, state: Any, action: dict[str, Any]) -> Stepped | None:
        """Applies ``action`` (the state is spent). None if the loader cannot."""
        ...


# ── the manifest and the schema ─────────────────────────────────────────────


def load_manifest(path: str | Path = MANIFEST_PATH) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_schema(game_version: str) -> dict[str, Any]:
    path = SPIRE_BENCH / "view-schema" / f"{game_version}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def schema_knows(schema: dict[str, Any], path: str) -> bool:
    """Whether ``path`` is a field of the schema or a container of fields."""
    return path in schema["fields"]


def manifest_problems(manifest: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """Why the manifest and a build's view schema disagree; empty when they agree.

    Every path the view withholds has exactly one manifest entry (or is a
    listed duplicate), and every field a constraint or a rule names exists.
    """
    problems = []
    if manifest.get("view_version") != schema.get("view_version"):
        problems.append(
            f"the manifest is for view {manifest.get('view_version')}, "
            f"the schema is {schema.get('view_version')}"
        )
    withheld = Counter(p for entry in manifest["hidden"] for p in entry["withheld"])
    withheld.update(manifest.get("duplicates", []))
    problems += [f"{p} is listed {n} times" for p, n in withheld.items() if n > 1]
    hidden = set(schema["hidden"])
    problems += [
        f"the view hides {p}, the manifest does not say why" for p in hidden - set(withheld)
    ]
    problems += [
        f"the manifest lists {p}, which the view does not hide" for p in set(withheld) - hidden
    ]
    for entry in manifest["hidden"]:
        for p in entry["constrained_by"]:
            if not schema_knows(schema, p):
                problems.append(f"{entry['id']}: {p} is not in the view")
        if entry["fill"] not in ("fresh", "sample", "infer"):
            problems.append(f"{entry['id']}: unknown fill {entry['fill']!r}")
    leaves = {
        re.split(r"[.\]]", p)[-1] for p, f in schema["fields"].items() if f["type"] == "string"
    }
    problems += [
        f"text field {t!r} is no string field of the view"
        for t in manifest["text"]
        if t not in leaves
    ]
    rule = manifest["random_after_step"]
    for p in rule["contents"] + rule["ignored"] + manifest["unordered"]:
        if not schema_knows(schema, p):
            problems.append(f"{p} is not in the view")
    return sorted(problems)


# ── comparing two views ─────────────────────────────────────────────────────

_ABSENT = "<absent>"


def _flat(node: Any, path: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            out.update(_flat(value, f"{path}.{key}" if path else key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            out.update(_flat(value, f"{path}[{i}]"))
    else:
        out[path] = node
    return out


def _schema_path(path: str, fields: dict[str, Any]) -> str | None:
    """The schema's name for a concrete path (``hand[2].stats.damage`` is
    ``hand[].stats.*``), or None for a path the schema does not have."""
    parts = re.sub(r"\[\d+\]", "[]", path).split(".")
    if parts and parts[0] == "combat" and len(parts) > 1:
        parts = parts[1:]  # the combat a mid-fight card selection embeds
    known = ""
    for part in parts:
        named = f"{known}.{part}" if known else part
        if named in fields:
            known = named
        elif f"{known}.*" in fields:
            known = f"{known}.*"
        else:
            return None
    return known


def _without(node: Any, names: set[str]) -> Any:
    if isinstance(node, dict):
        return {k: _without(v, names) for k, v in node.items() if k not in names}
    if isinstance(node, list):
        return [_without(v, names) for v in node]
    return node


def _canonical(view: dict[str, Any], unordered: list[str], text: set[str]) -> dict[str, Any]:
    """``view`` with each list whose order says nothing put in one order: by
    what is compared of each element, not by the referee's own sort."""
    out = dict(view)
    for name in unordered:
        if isinstance(out.get(name), list):
            out[name] = sorted(
                out[name], key=lambda item: json.dumps(_without(item, text), sort_keys=True)
            )
    if isinstance(out.get("combat"), dict):
        out["combat"] = _canonical(out["combat"], unordered, text)
    return out


@dataclass(frozen=True)
class Difference:
    index: int
    decision: str
    path: str
    observed: Any
    loaded: Any


def _top(path: str) -> str:
    return re.split(r"[.\[]", path, maxsplit=1)[0]


def compare(
    observed: dict[str, Any],
    loaded: dict[str, Any],
    schema: dict[str, Any],
    manifest: dict[str, Any],
    omits: tuple[str, ...] = (),
    skip: tuple[str, ...] = (),
) -> list[tuple[str, Any, Any]]:
    """``(path, observed, loaded)`` wherever the two views disagree on a
    schema field. Text fields, ``omits`` and ``skip`` (top-level names) are
    left out; so is anything the schema does not define."""
    text = set(manifest["text"])
    a = _flat(_canonical(observed, manifest["unordered"], text))
    b = _flat(_canonical(loaded, manifest["unordered"], text))
    out = []
    for path in sorted(set(a) | set(b)):
        if _omitted(path, omits) or _top(path) in skip:
            continue
        if re.split(r"[.\]]", path)[-1] in text:
            continue
        if _schema_path(path, schema["fields"]) is None:
            continue
        if a.get(path, _ABSENT) != b.get(path, _ABSENT):
            out.append((path, a.get(path, _ABSENT), b.get(path, _ABSENT)))
    return out


def _omitted(path: str, omits: tuple[str, ...]) -> bool:
    """Whether ``path`` is under a field the loader omits: a top-level name
    (``map``) or a dotted path under one (``player.cards_played_this_turn``)."""
    plain = re.sub(r"\[\d+\]", "", path)
    return any(plain == omit or plain.startswith(omit + ".") for omit in omits)


def _cards(view: dict[str, Any], piles: list[str]) -> Counter[tuple[str, bool]]:
    return Counter(
        (str(card.get("id")), bool(card.get("upgraded")))
        for pile in piles
        for card in view.get(pile) or []
    )


def compare_stepped(
    observed: dict[str, Any],
    stepped: dict[str, Any],
    schema: dict[str, Any],
    manifest: dict[str, Any],
    omits: tuple[str, ...] = (),
) -> list[tuple[str, Any, Any]]:
    """Like :func:`compare`, for a step that used sampled hidden state.

    Which card is in which pile depends on the hidden draw order, so the
    piles are compared by size, and all of them together by content: a step
    may move a card anywhere, but it may not lose, add or change one unseen.
    """
    rule = manifest["random_after_step"]
    piles = [p for p in rule["contents"] if p not in omits]
    out = compare(
        observed, stepped, schema, manifest, omits, skip=tuple(rule["contents"] + rule["ignored"])
    )
    for pile in piles:
        sizes = len(observed.get(pile) or []), len(stepped.get(pile) or [])
        if sizes[0] != sizes[1]:
            out.append((f"{pile} (size)", *sizes))
    seen, made = _cards(observed, piles), _cards(stepped, piles)
    if seen != made:
        out.append(
            (
                "cards in all piles",
                sorted((seen - made).elements()),
                sorted((made - seen).elements()),
            )
        )
    return out


# ── the checks ──────────────────────────────────────────────────────────────


@dataclass
class Report:
    decisions: int = 0
    loaded: int = 0
    omits: tuple[str, ...] = ()
    round_trip: list[Difference] = field(default_factory=list)
    stepped: int = 0
    screen_changes: int = 0
    cannot_step: int = 0
    desyncs: list[Difference] = field(default_factory=list)
    random_steps: int = 0
    random_desyncs: int = 0
    #: What differed on those steps, of what no sample can change.
    random_differences: list[Difference] = field(default_factory=list)
    resampled: int = 0
    resample: list[Difference] = field(default_factory=list)
    hidden_equal: int = 0

    @property
    def passed(self) -> dict[str, bool]:
        return {
            # Nothing loaded proves nothing.
            "round_trip": self.loaded > 0 and not self.round_trip,
            "one_step": self.stepped > 0 and not self.desyncs,
            # The projections agree, and the fill seed reaches the hidden state.
            "resample": self.resampled > 0
            and not self.resample
            and self.hidden_equal < self.resampled,
        }

    @property
    def ok(self) -> bool:
        return all(self.passed.values())

    def summary(self) -> dict[str, Any]:
        def first(diffs: list[Difference]) -> list[dict[str, Any]]:
            return [d.__dict__ for d in diffs[:5]]

        def by_path(diffs: list[Difference]) -> dict[str, int]:
            paths = Counter(re.sub(r"\[\d+\]", "[]", d.path) for d in diffs)
            return dict(paths.most_common(5))

        return {
            "passed": self.passed,
            "decisions": self.decisions,
            "loaded": self.loaded,
            "omits": list(self.omits),
            "round_trip": {
                "decisions_differing": len({d.index for d in self.round_trip}),
                "by_field": by_path(self.round_trip),
                "first": first(self.round_trip),
            },
            "one_step": {
                "stepped": self.stepped,
                "desyncs": len({d.index for d in self.desyncs}),
                "per_1000": round(1000 * len({d.index for d in self.desyncs}) / self.stepped, 1)
                if self.stepped
                else None,
                "by_field": by_path(self.desyncs),
                "first": first(self.desyncs),
                "random_steps": self.random_steps,
                "random_desyncs": self.random_desyncs,
                "random_by_field": by_path(self.random_differences),
                "not_compared_screen_changed": self.screen_changes,
                "cannot_step": self.cannot_step,
            },
            "resample": {
                "resampled": self.resampled,
                "projections_differing": len({d.index for d in self.resample}),
                "hidden_equal": self.hidden_equal,
                "first": first(self.resample),
            },
        }


def _same_screen(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether a step stayed on its screen: what a new screen holds (a reward,
    a room, the next fight) is hidden until it opens."""
    return (
        a.get("decision") == b.get("decision")
        and (a.get("context") or {}).get("floor") == (b.get("context") or {}).get("floor")
        and a.get("encounter_id") == b.get("encounter_id")
    )


def check(
    loader: Loader,
    recording: list[Step],
    *,
    schema: dict[str, Any],
    manifest: dict[str, Any] | None = None,
    fill_seed: int = 0,
    resample_every: int = 1,
) -> Report:
    """Runs the three checks over one recording.

    Args:
        loader: the loader under test.
        recording: an episode's decisions in order.
        schema: the view schema of the recording's game build.
        manifest: the hidden-state manifest (the repo's by default).
        fill_seed: the first fill seed; the resample check uses the next one.
        resample_every: resample every n-th loaded decision (it costs a load).
    """
    manifest = manifest or load_manifest()
    report = Report(decisions=len(recording), omits=tuple(loader.omits))
    carry: Any = None
    for i, step in enumerate(recording):
        obs = step.observation
        kind = str(obs.get("decision"))
        if not loader.supports(obs):
            carry = loader.watch(obs, carry)
            continue
        before = carry
        state, carry = loader.load(obs, fill_seed, before)
        report.loaded += 1
        for path, seen, got in compare(obs, loader.project(state), schema, manifest, loader.omits):
            report.round_trip.append(Difference(i, kind, path, seen, got))

        if (report.loaded - 1) % resample_every == 0:
            other, _ = loader.load(obs, fill_seed + 1, before)
            report.resampled += 1
            for path, seen, got in compare(
                obs, loader.project(other), schema, manifest, loader.omits
            ):
                report.resample.append(Difference(i, kind, path, seen, got))
            if loader.hidden(other) == loader.hidden(state):
                report.hidden_equal += 1

        nxt = recording[i + 1].observation if i + 1 < len(recording) else None
        if step.action is None or nxt is None:
            continue
        if not _same_screen(obs, nxt):
            report.screen_changes += 1
            continue
        stepped = loader.step(state, step.action)
        if stepped is None:
            report.cannot_step += 1
            continue
        if stepped.random:
            # The step used hidden state the loader sampled: only what the
            # manifest says no sample can change is compared, and a
            # difference is reported, not failed.
            report.random_steps += 1
            masked = compare_stepped(nxt, stepped.view, schema, manifest, loader.omits)
            report.random_desyncs += bool(masked)
            report.random_differences += [Difference(i, kind, *diff) for diff in masked]
            continue
        report.stepped += 1
        diffs = compare(nxt, stepped.view, schema, manifest, loader.omits)
        report.desyncs += [Difference(i, kind, path, seen, got) for path, seen, got in diffs]
    return report
