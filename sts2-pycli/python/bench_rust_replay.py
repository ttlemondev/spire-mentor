"""Replay Spire Bench transcripts on the Rust engine with the referee's dice.

GH #2131's first step: can the Rust engine stand in for the C# referee? A
transcript holds every command an episode sent to its referee host, but only
the digest of each reply. So each episode is played twice, in lockstep, from
its transcript:

* **C#:** a plain host with ``STS2_KEYED_RNG=1`` and the episode key. It plays
  the referee's game (same dice, same interactive screens) but shows the full
  state. Its final result is checked against the episode's scored result, so
  a replay that drifted from the original episode cannot pass as a match.
* **Rust:** ``RustGame`` in the agent lane's mode (GH #1610), C# dialect, with
  the same key armed (``sts2_rs.arm_referee_key``).

After every command the two views are reduced to one projection
(:func:`project`) and compared. An episode **matches** when every projection
agrees to the end and both reach the same result. Everything else is a
mismatch, bucketed by its first diverging field: a crash, a command one side
refuses, an unfinished replay, a C# replay that does not reproduce the scored
episode.

What the projection compares, and what it leaves out, is listed in
:data:`COMPARED` and :data:`NOT_COMPARED`.

Usage::

    uv run python python/bench_rust_replay.py \\
        --state ~/runs/spire-bench-allchar-v3/state-v0.111.0 \\
        --season-key cd --limit 50 --procs 8 --out /tmp/replay.jsonl
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sys
import time
import traceback
from collections import Counter
from pathlib import Path
from typing import Any

#: What :func:`project` compares, from the referee's allow-list
#: (``RefereeView.BuildAllow``). Strict unless marked soft (counted per
#: episode, not failed). A field one side leaves empty is not compared;
#: the summary's ``coverage_steps`` counts those steps per field.
COMPARED = (
    "decision type",
    "player: hp, max hp, block, gold, energy, max energy, stars, powers (id, amount)",
    "master deck in order (id, upgraded); relics in order; potion belt by slot",
    "hand in order (id, upgraded, cost; X-cost cards without cost)",
    "draw pile in draw order, discard and exhaust piles in order, their counts",
    "orbs (type, passive, evoke); Osty (alive, hp, max hp, block); round",
    "enemies: id, hp, max hp, block, powers, first intent (type, damage, hits)",
    "card reward and card select cards (select rows by index); rewards (type, id, amount)",
    "event options that can be taken, by index; shop wares in stock (id, cost)",
    "map choices (column, row, room type); select min/max; the run's result",
    "Crystal Sphere: divinations left/total, every cell's fog and cleared item piece",
    "soft: further intents of a move; enemy titles",
)

#: On the allow-list but not compared, or compared only loosely.
NOT_COMPARED = (
    "all display text: titles, descriptions, vars, keywords, card stats",
    "event option titles (the agent lane's are developer shorthand)",
    "relic counters, wax/melted status; potion targets",
    "card flags: can_play, target_type, afflictions, enchantments, retain, replay",
    "player combat history counters (cards played this turn, hits, ...)",
    "dead and removed enemies; stolen cards; enemy slots and combat ids",
    "the map itself (rows, children, bosses), only the choices",
    "legal_actions as a list (an action the transcript sends that Rust refuses fails)",
)


#: Ids the Rust view spells differently from C#'s (view-only gaps, listed
#: in :data:`NOT_COMPARED`): the agent lane's potion id, the per-encounter
#: Wriggler kind.
ALIASES = {"CLARITY": "CLARITYEXTRACT", "DENSEVEGETATIONWRIGGLER": "WRIGGLER"}

#: A cleared Crystal Sphere cell's item fields (``RefereeView`` ``cells[].item``).
_SPHERE_ITEM = ("kind", "part_x", "part_y", "width", "height")

#: Power ids (``_POWER`` stripped) the Rust view spells differently.
POWER_ALIASES = {"CLARITY": "CLARITYEXTRACT", "FREE": "FREEPOWER"}

#: Out-of-combat potion actions the agent lane appends to an event's options.
OOC_OPTIONS = ("Discard Potion", "Use Potion Ooc")

#: Intent kinds the engine lacks (``CardDebuffIntent``, #351): view-only.
INTENT_ALIASES = {"CardDebuff": "Debuff"}

#: X-cost cards, learned from the Rust view (``base_cost == -1``): C# shows
#: the energy an X card would spend, Rust 0, so their cost is not compared.
X_COST: set[str] = set()


def _canon(x: Any) -> str:
    from agent_parity import canon

    c = canon(x)
    return ALIASES.get(c, c)


def _card(c: dict[str, Any]) -> tuple[str, bool]:
    return (_canon(c.get("id") or c.get("name")), bool(c.get("upgraded")))


def _power(p: dict[str, Any]) -> tuple[str, Any]:
    """(id, amount); C# ids end in ``_POWER`` (``WEAK_POWER``), Rust's not."""
    from agent_parity import canon

    c = canon(p.get("id") or p.get("name"))
    if c.endswith("POWER") and len(c) > 5:
        c = c[: -len("POWER")]
    return (POWER_ALIASES.get(c, c), p.get("amount"))


def _powers(xs: Any) -> list[tuple[str, Any]]:
    return sorted(_power(p) for p in xs or [] if isinstance(p, dict))


def _pile(xs: Any) -> list[tuple[str, bool]] | None:
    return [_card(c) for c in xs] if isinstance(xs, list) else None


def project(view: dict[str, Any]) -> dict[str, Any]:
    """The comparable part of one view (both engines' C# dialect)."""
    from agent_parity import canon
    from run_parity import _deck_multiset, _player_of, _potion_list, _relic_set

    decision = view.get("decision") or view.get("type")
    p = _player_of(view)
    out: dict[str, Any] = {
        "decision": decision,
        "hp": p.get("hp"),
        "max_hp": p.get("max_hp"),
        "gold": p.get("gold"),
        "deck": sorted(_deck_multiset(p).items()),
        # The master deck in order: the order the next shuffle starts from.
        "deck_order": _pile(p.get("deck")),
        "relics": _relic_set(p),
        "potions": [ALIASES.get(x, x) for x in _potion_list(p)],
    }
    if decision == "combat_play":
        out["block"] = p.get("block")
        out["energy"] = view.get("energy", p.get("energy"))
        for c in view.get("hand") or []:
            if c.get("base_cost") == -1:
                X_COST.add(_card(c)[0])
        out["hand"] = [
            (*_card(c), None if _card(c)[0] in X_COST else c.get("cost"))
            for c in view.get("hand") or []
        ]
        for pile in ("draw_pile", "discard_pile", "exhaust_pile"):
            v = view.get(pile)
            n = view.get(f"{pile}_count", view.get(f"{pile}_size"))
            out[f"{pile}_count"] = len(v) if isinstance(v, list) else n
        # The draw pile in draw order (the referee sends it sorted; the order
        # is the state a later draw reveals), the others as they lie.
        out["draw_order"] = _pile(view.get("draw_pile"))
        out["discard_order"] = _pile(view.get("discard_pile"))
        out["exhaust_order"] = _pile(view.get("exhaust_pile"))
        out["player_powers"] = _powers(view.get("player_powers"))
        out["round"] = view.get("round")
        out["max_energy"] = view.get("max_energy")
        out["stars"] = view.get("stars")
        out["orbs"] = [
            (_canon(o.get("type") or o.get("name")), o.get("passive"), o.get("evoke"))
            for o in view.get("orbs") or []
        ] or None
        osty = view.get("osty")
        out["osty"] = (
            (osty.get("alive"), osty.get("hp"), osty.get("max_hp"), osty.get("block"))
            if isinstance(osty, dict)
            else None
        )
        out["enemies"] = [
            (
                # C#'s id, Rust's kind (BRUTE_RUBY_RAIDER, BruteRubyRaider).
                _canon(e.get("id") or e.get("kind")),
                e.get("hp"),
                e.get("max_hp"),
                e.get("block"),
                [
                    (
                        INTENT_ALIASES.get(str(i.get("type")), str(i.get("type"))),
                        i.get("damage"),
                        i.get("hits") or (1 if i.get("damage") is not None else None),
                    )
                    for i in e.get("intents") or []
                    if isinstance(i, dict)
                ][:1],
                _powers(e.get("powers")),
            )
            for e in view.get("enemies") or []
        ]
        out["~enemy_titles"] = [str(e.get("name")) for e in view.get("enemies") or []]
        # Soft: Rust's view shows only a move's first intent (sts2-wire
        # `emit/combat.rs`, a known telegraph gap), so the rest is counted,
        # not failed.
        out["~intent_tail"] = [
            sorted(str(i.get("type")) for i in e.get("intents") or [] if isinstance(i, dict))
            for e in view.get("enemies") or []
        ]
    elif decision == "card_select":
        out["cards"] = [(c.get("index"), *_card(c)) for c in view.get("cards") or []]
        # C#'s "any number" is 999999999 (GH #2141 made the rest agree).
        n = len(view.get("cards") or [])
        mx = view.get("max_select")
        out["select"] = (view.get("min_select"), min(mx, n) if isinstance(mx, int) else mx)
    elif decision == "crystal_sphere":
        out["divinations"] = (view.get("divinations_left"), view.get("divinations_total"))
        out["cells"] = [
            (
                c.get("x"),
                c.get("y"),
                bool(c.get("hidden")),
                tuple((c.get("item") or {}).get(k) for k in _SPHERE_ITEM)
                if c.get("item")
                else None,
            )
            for c in view.get("cells") or []
        ]
    elif decision == "card_reward":
        out["cards"] = [_card(c) for c in view.get("cards") or []]
    elif decision == "rewards":
        out["rewards"] = sorted(
            (str(x.get("type")), _canon(x.get("id")) if x.get("id") else None, x.get("amount"))
            for x in view.get("rewards") or []
            if isinstance(x, dict)
        )
    elif decision == "event_choice":
        # C# lists locked options too; the agent lane leaves them out.
        # The agent lane adds its out-of-combat "Discard Potion" (no id).
        # The indices of the options that can be taken: the agent lane
        # keeps C#'s numbering, so equal sets mean ``option_index`` names
        # the same slot. Titles are not compared (Rust's are shorthand).
        out["options"] = sorted(
            o.get("index")
            for o in view.get("options") or []
            if not o.get("is_locked")
            and not (o.get("title") in OOC_OPTIONS and not o.get("text_key"))
        )
    elif decision == "shop":
        # What can still be bought. A sold slot is "?" in C# and keeps its
        # item in Rust; C#'s ``is_stocked`` is Rust's ``is_available`` (Rust's
        # ``is_stocked`` means affordable). Look at every list: the Fake
        # Merchant sells no cards.
        flag = (
            "is_available"
            if any(
                "is_available" in x
                for k in ("cards", "relics", "potions")
                for x in view.get(k) or []
                if isinstance(x, dict)
            )
            else "is_stocked"
        )
        out["wares"] = sorted(
            (str(k), canon(x.get("id")), x.get("cost"))
            for k in ("cards", "relics", "potions")
            for x in view.get(k) or []
            if isinstance(x, dict) and x.get(flag, True)
        )
    elif decision == "map_select":
        # Column, row and room type (GH #2142 gave the boss choice its row
        # and type).
        out["choices"] = sorted(
            (c.get("col"), c.get("row"), c.get("type")) for c in view.get("choices") or []
        )
    elif decision == "game_over":
        out["victory"] = view.get("victory")
        # C# reports 0 HP once The Architect's epilogue ends the run.
        out.pop("hp")
    return out


def diff(cs: dict[str, Any], rs: dict[str, Any], *, soft: bool = False) -> list[str]:
    """Differing fields; ``soft`` picks the counted-not-failed ones (``~``).

    A field one side leaves empty (``None``) is not compared: the view does
    not carry it there. :func:`coverage` counts how often that happens, so a
    field that is never compared shows up as such instead of as a match.
    """
    keys = [k for k in dict.fromkeys([*cs, *rs]) if k.startswith("~") == soft]
    return [
        f"{k}: cs={cs.get(k)!r} rs={rs.get(k)!r}"
        for k in keys
        if cs.get(k) is not None and rs.get(k) is not None and cs.get(k) != rs.get(k)
    ]


def coverage(cov: Counter[str], cs: dict[str, Any], rs: dict[str, Any]) -> None:
    """Per key: compared (both set), or set on one side only."""
    for k in dict.fromkeys([*cs, *rs]):
        c, r = cs.get(k) is not None, rs.get(k) is not None
        if c or r:
            cov[f"{k}|{'both' if c and r else 'cs_only' if c else 'rs_only'}"] += 1


def _err(v: Any) -> str | None:
    if isinstance(v, dict) and (v.get("type") == "error" or v.get("error")):
        return str(v.get("message") or v.get("error"))
    return None


def replay_one(path: str, season_key: bytes, results: dict[str, str]) -> dict[str, Any]:
    """Replays one transcript; one result row."""
    from game_modes import GAME_MODES

    os.environ.update(GAME_MODES)
    os.environ["STS2_KEYED_RNG"] = "1"
    from spire_bench.keys import episode_key
    from sts2_client import Game
    from workbench.backends.base import make_backend

    rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]
    head = rows[0]
    cmds = [r["cmd"] for r in rows[1:] if r.get("type") == "command"]
    key_hex = episode_key(season_key, head["agent_id"], head["episode_no"])
    out: dict[str, Any] = {
        "episode": head["episode_id"],
        "character": head["character"],
        "commands": len(cmds),
        "scored": results.get(head["episode_id"]),
    }
    g = r = None
    step = 0
    t0 = time.time()
    try:
        g = Game()
        r = make_backend("rust", target_convention="csharp", agent_lane=True)()
        start = cmds[0]
        assert start["cmd"] == "start_run", start
        cs = g.send({**start, "rng_key": key_hex})
        rs = r.start(
            character=start["character"],
            seed=start["seed"],
            ascension=start["ascension"],
            act1=start.get("act1", "roll"),
            game_mode=start.get("game_mode"),
            interactive_potion_swap=True,
            rng_key=bytes.fromhex(key_hex),
            referee=True,
        )
        soft: Counter[str] = Counter()
        out["soft"] = soft
        cov: Counter[str] = Counter()
        out["coverage"] = cov
        for step, cmd in enumerate(cmds[1:], start=1):
            pr = project(rs)
            pc = project(cs)
            coverage(cov, pc, pr)
            for f in diff(pc, pr, soft=True):
                soft[f.split(":")[0]] += 1
            if fields := diff(pc, pr):
                out.update(
                    status="diverged",
                    step=step,
                    decision=pc.get("decision"),
                    fields=fields[:6],
                    last=cmds[max(0, step - 3) : step],
                    next=cmd,
                )
                if os.environ.get("REPLAY_VIEWS"):
                    out.update(cs_view=cs, rs_view=rs)
                return out
            prev_cs, prev_rs = cs, rs
            cs = g.send(cmd)
            if e := _err(cs):
                out.update(status="cs_refused", step=step, error=e, cmd=cmd)
                return out
            rs = r.act(cmd["action"], **(cmd.get("args") or {}))
            if e := _err(rs):
                out.update(
                    status="rs_refused", step=step, error=e, cmd=cmd, decision=pc.get("decision")
                )
                if os.environ.get("REPLAY_VIEWS"):
                    out.update(cs_view=prev_cs, rs_view=prev_rs, last=cmds[max(0, step - 3) : step])
                return out
        pr = project(rs)
        pc = project(cs)
        if fields := diff(pc, pr):
            out.update(
                status="diverged", step=len(cmds), decision=pc.get("decision"), fields=fields
            )
            return out
        if pc.get("decision") != "game_over":
            out.update(status="unfinished", step=len(cmds), decision=pc.get("decision"))
            return out
        won = "won" if pc.get("victory") else "lost"
        if out["scored"] not in (None, won):
            out.update(status="cs_not_reproduced", replayed=won)
            return out
        out.update(status="match", result=won)
        return out
    except Exception as exc:
        out.update(
            status="crash",
            step=step,
            error=f"{type(exc).__name__}: {exc}",
            tb=traceback.format_exc()[-1500:],
        )
        return out
    finally:
        out["seconds"] = round(time.time() - t0, 1)
        for b in (g, r):
            try:
                if b is not None:
                    b.close()
            except Exception:
                pass


def _scored(state: Path) -> dict[str, str]:
    """episode id -> won/lost, from the bench's episode log."""
    out: dict[str, str] = {}
    for line in (state / "episodes.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("type") == "end" and row.get("status"):
            out[row["episode_id"]] = str(row["status"])
    return out


def _work(args: tuple[str, bytes, dict[str, str]]) -> dict[str, Any]:
    return replay_one(*args)


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    status = Counter(r["status"] for r in rows)
    first = Counter(
        f"{r['status']}:{r.get('decision')}:{str((r.get('fields') or [r.get('error') or ''])[0]).split(':')[0]}"
        for r in rows
        if r["status"] != "match"
    )
    by_char: dict[str, dict[str, int]] = {}
    for r in rows:
        c = by_char.setdefault(r["character"], {"episodes": 0, "match": 0})
        c["episodes"] += 1
        c["match"] += r["status"] == "match"
    return {
        "episodes": n,
        "by_character": by_char,
        "match": status["match"],
        "match_share": round(status["match"] / n, 4) if n else None,
        "status": dict(status),
        "first_divergence_buckets": dict(first.most_common(40)),
        "soft_gap_episodes": dict(Counter(k for r in rows for k in r.get("soft") or {})),
        "coverage_steps": dict(
            sorted(sum((Counter(r.get("coverage") or {}) for r in rows), Counter()).items())
        ),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--state", type=Path, required=True, help="a gateway state dir")
    ap.add_argument("--season-key", required=True, help="the season key as hex (repeated if short)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--character", default="")
    ap.add_argument("--procs", type=int, default=4)
    ap.add_argument(
        "--episodes",
        type=Path,
        help="replay only these episodes: a file of episode ids, or a replay "
        "jsonl whose non-matching rows to rerun",
    )
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)

    key = bytes.fromhex(a.season_key)
    if len(key) < 32:
        key = (key * 32)[:32]
    paths = sorted((a.state / "transcripts").glob("*.jsonl"))
    if a.character:
        paths = [
            p
            for p in paths
            if json.loads(p.open(encoding="utf-8").readline()).get("character") == a.character
        ]
    if a.episodes:
        text = a.episodes.read_text(encoding="utf-8").splitlines()
        want = {
            (json.loads(t)["episode"] if t.startswith("{") else t.strip())
            for t in text
            if t.strip() and not (t.startswith("{") and json.loads(t)["status"] == "match")
        }
        paths = [p for p in paths if p.stem in want]
    if a.limit:
        paths = paths[: a.limit]
    scored = _scored(a.state)
    jobs = [(str(p), key, scored) for p in paths]
    rows: list[dict[str, Any]] = []
    with a.out.open("w", encoding="utf-8") as fh, mp.get_context("spawn").Pool(a.procs) as pool:
        for row in pool.imap_unordered(_work, jobs):
            rows.append(row)
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            if len(rows) % 10 == 0:
                s = summarize(rows)
                print(f"{len(rows)}/{len(jobs)} match {s['match']} {s['status']}", flush=True)
    summary = summarize(rows)
    a.out.with_suffix(".summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
