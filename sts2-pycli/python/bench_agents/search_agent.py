"""Our search agent (PPO run policy + MCTS fights) through the Spire Bench SDK.

    uv run python python/bench_agents/search_agent.py --url http://127.0.0.1:8640 \\
        --token <token> --character Ironclad --ascension 10 --episodes 4

``--instinct`` plays Instinct (the e2e student, no search) instead
(``bench_agents.instinct_policy``); the search and PPO answer only where it
cannot, and each such decision counts as a fallback.

Each episode is ``headless_eval.play_one_headless_session`` against a
:class:`RefereeGame`: the same decision stack as the headless rung, fed only
the referee's observation (``bench_agents.referee_game``).

``--procs N`` (with ``--out``) plays the episodes in N processes that take
episode indices from a shared queue (:mod:`work_queue`, claims under
``<out>.claims/``), so every process stays busy until the last episode
starts. A local arm plays seed ``--seed-base + index`` and a paired arm
episode ``--seed-base + index``, whichever process takes it; a referee arm's
episode numbers come from the gateway, which hands them out in start order.
A stopped run resumes: the indices already in ``--out`` are skipped.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import random
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import work_queue
from concurrency import AutoConcurrency
from game_modes import apply_game_modes
from headless_eval import play_one_headless_session
from realgame_mcts import DEFAULT_SIMS_BOSS, DEFAULT_SIMS_REGULAR
from realgame_ppo import PpoPolicyCache
from spire_bench.client import SpireBench
from sts2_hint.recommender import RecommendConfig

from bench_agents.instinct_policy import InstinctPolicy
from bench_agents.keyed_game import KeyedLocalGame
from bench_agents.referee_game import RefereeGame


def _start_row_dump(root: str | None, i: int) -> Path | None:
    """Point the Rust row dump at a fresh file for episode ``i`` of this process."""
    if root is None:
        return None
    part = Path(root) / f"part.{os.getpid()}.{i}.jsonl"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_text("", encoding="utf-8")
    os.environ["STS2_E2E_ROW_DUMP"] = str(part)
    return part


def _finish_row_dump(part: Path | None, root: str | None, row: dict[str, Any]) -> None:
    """Gzip the episode's rows under ``<root>/<arm>/<episode_id>.jsonl.gz``."""
    if part is None or root is None:
        return
    os.environ.pop("STS2_E2E_ROW_DUMP", None)
    # The referee chooses the episode id; keep it to one plain file name.
    name = (
        re.sub(r"[^A-Za-z0-9_.-]", "_", str(row["episode_id"] or f"seed-{row['seed']}")).lstrip(".")
        or "episode"
    )
    out = Path(root) / row["arm"] / f"{name}.jsonl.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    with part.open("rb") as src, gzip.open(out, "wb") as dst:
        shutil.copyfileobj(src, dst)
    part.unlink()


def _claims(out: Path) -> Path:
    return out.with_name(out.name + ".claims")


def _played(out: Path) -> set[int]:
    """Episode indices with a row in ``out``."""
    if not out.exists():
        return set()
    with open(out, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    return {int(r["index"]) for r in rows if r.get("index") is not None}


def _launch(args: argparse.Namespace, procs: int, argv: list[str]) -> int:
    """Run ``procs`` workers over the episode queue; report the lost ones."""
    out: Path = args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    played = _played(out)

    def done(key: object) -> bool:
        return int(str(key)) in played

    # Nothing runs yet, so a claim without a row is a stopped worker's.
    work_queue.release(_claims(out), done)
    workers = work_queue.spawn(
        procs,
        lambda k: [__file__, *argv, "--proc", str(k)],
        out.with_name(out.name + ".logs"),
        args.nice,
    )
    codes = [p.wait() for p in workers]
    played = _played(out)
    lost = work_queue.unfinished(_claims(out), done)
    missing = args.episodes - len(played)
    print(json.dumps({"exit_codes": codes, "played": len(played), "unfinished": lost}))
    return 1 if lost or missing or any(codes) else 0


def _ctl(out: Path) -> Path:
    """The ``--procs auto`` control dir: workers' progress and stop flags."""
    return out.with_name(out.name + ".ctl")


class _CountingBench(SpireBench):
    """A client that publishes how many actions it has sent (``--procs auto``
    measures throughput from these)."""

    def __init__(self, *a: Any, progress: Path | None = None, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.progress = progress
        self.steps = 0
        self._written = 0.0

    def step(self, actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = super().step(actions)
        self.steps += len(actions)
        now = time.monotonic()
        if self.progress is not None and now - self._written >= 2.0:
            self._written = now
            # Telemetry only: a failed write must never cost the episode.
            try:
                tmp = self.progress.with_name(self.progress.name + ".tmp")
                tmp.write_text(str(self.steps), encoding="utf-8")
                tmp.replace(self.progress)
            except OSError:
                pass
        return out


def _launch_auto(args: argparse.Namespace, argv: list[str]) -> int:
    """``--procs auto``: as many agents as raise throughput (``concurrency``).

    Agents join at once and leave only between episodes (an abandoned
    episode is a loss): a retired agent finishes the one it holds.
    """
    out: Path = args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    ctl_dir = _ctl(out)
    shutil.rmtree(ctl_dir, ignore_errors=True)
    ctl_dir.mkdir(parents=True)
    played = _played(out)

    def done(key: object) -> bool:
        return int(str(key)) in played

    work_queue.release(_claims(out), done)
    shards = len(args.url.split(","))
    left = args.episodes - len(played)
    mem = work_queue.available_memory()
    # ~120 MB per agent; keep 2 GB for everything else.
    by_mem = (mem - 2 * 2**30) // (150 * 2**20) if mem else 10**6
    ceiling = max(shards, min(args.max_procs or 8 * work_queue.default_workers(), by_mem, left))
    ctl = AutoConcurrency(start=max(shards, 4), ceiling=ceiling, floor=shards)
    log_dir = out.with_name(out.name + ".logs")
    procs: dict[int, Any] = {}
    retired: set[int] = set()
    next_k = 0
    target = ctl.start

    def unclaimed() -> int:
        claims = _claims(out)
        taken = {int(p.name) for p in claims.iterdir()} if claims.is_dir() else set()
        return sum(1 for i in range(args.episodes) if i not in played and i not in taken)

    def progress() -> int:
        total = 0
        for p in ctl_dir.glob("progress.*[0-9]"):
            try:
                total += int(p.read_text(encoding="utf-8") or 0)
            except (OSError, ValueError):
                pass
        return total

    def active() -> list[int]:
        return sorted(k for k, p in procs.items() if p.poll() is None and k not in retired)

    while True:
        live = active()
        # Grow: new agents take the next unclaimed episodes.
        while len(live) < target and (next_k < shards or unclaimed() > 0):
            procs[next_k] = work_queue.spawn_one(
                next_k, lambda k: [__file__, *argv, "--proc", str(k)], log_dir, args.nice
            )
            live.append(next_k)
            next_k += 1
        # Shrink: retire the newest; the first `shards` keep every shard served.
        for k in sorted(live, reverse=True)[: max(0, len(live) - target)]:
            if k >= shards:
                (ctl_dir / f"stop.{k}").touch()
                retired.add(k)
        if all(p.poll() is not None for p in procs.values()):
            break
        # Measure only once every agent plays: a new one loads its net and
        # starts an episode first, and a doubling started early reads low.
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and any(
            not (ctl_dir / f"progress.{k}").exists() for k in active()
        ):
            time.sleep(2)
        time.sleep(args.auto_settle)
        c0, t0 = progress(), time.monotonic()
        time.sleep(args.auto_window)
        rate = (progress() - c0) / (time.monotonic() - t0)
        n = len(active())
        if unclaimed() > 0 and n > 0:
            target = ctl.observe(n, rate)
        row = {"t": time.time(), "agents": n, "decisions_per_s": round(rate, 1)}
        row |= {"next": target, "phase": ctl.phase, "unclaimed": unclaimed()}
        print(json.dumps(row), flush=True)
        with open(ctl_dir / "control.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    codes = [p.wait() for p in procs.values()]
    played = _played(out)
    lost = work_queue.unfinished(_claims(out), done)
    missing = args.episodes - len(played)
    print(json.dumps({"exit_codes": codes, "played": len(played), "unfinished": lost}))
    return 1 if lost or missing or any(codes) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--url",
        default="http://127.0.0.1:8640",
        help="the gateway; comma-separated URLs (a sharded gateway's ports) "
        "spread the --procs workers over them",
    )
    ap.add_argument("--token", default="")
    ap.add_argument("--character", default="Ironclad")
    ap.add_argument("--ascension", type=int, default=0)
    ap.add_argument(
        "--game-mode",
        default="standard",
        choices=("standard", "dread"),
        help="the referee episodes' game mode; dread is ascension 10 on v0.113.0+",
    )
    ap.add_argument("--episodes", type=int, default=1)
    ap.add_argument(
        "--row-dump-dir",
        default=None,
        help="dump every policy row the net is fed (STS2_E2E_ROW_DUMP) to "
        "<dir>/<arm>/<episode_id>.jsonl.gz, one file per episode",
    )
    ap.add_argument("--sims-regular", type=int, default=DEFAULT_SIMS_REGULAR)
    ap.add_argument("--sims-boss", type=int, default=DEFAULT_SIMS_BOSS)
    ap.add_argument("--model", default=None)
    ap.add_argument("--max-run-seconds", type=float, default=3600.0)
    ap.add_argument("--out", type=Path, default=None, help="JSONL of outcomes and receipts")
    ap.add_argument(
        "--local",
        action="store_true",
        help="the control arm: the same agent on a plain headless host, which "
        "shows the full state (world RNG, enemy move state, draw order)",
    )
    ap.add_argument("--seed-base", type=int, default=0, help="--local seeds")
    ap.add_argument(
        "--paired-season-key",
        default=None,
        help="--local only: play the referee episodes' dice (a dev season's key, hex) "
        "on a keyed host with the full view, episode --seed-base + i of --paired-agent",
    )
    ap.add_argument("--paired-agent", default=None, help="the referee arm's agent id")
    ap.add_argument("--instinct", action="store_true", help="play Instinct, not the search")
    ap.add_argument(
        "--instinct-weights",
        type=Path,
        help="an Instinct net (.e2ew) other than the committed one, e.g. a later milestone",
    )
    ap.add_argument(
        "--procs",
        default="1",
        help="play the episodes in this many processes (0: 1.5 per CPU); 'auto': as "
        "many as raise throughput against the gateway, found by measuring "
        "(concurrency.AutoConcurrency); needs --out",
    )
    ap.add_argument("--max-procs", type=int, default=0, help="--procs auto's ceiling")
    ap.add_argument(
        "--auto-settle", type=float, default=10.0, help="--procs auto: seconds before measuring"
    )
    ap.add_argument(
        "--auto-window", type=float, default=40.0, help="--procs auto: seconds per measurement"
    )
    ap.add_argument("--nice", type=int, default=0, help="--procs workers' nice level")
    ap.add_argument("--proc", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.paired_season_key and not (args.local and args.paired_agent):
        ap.error("--paired-season-key needs --local and --paired-agent")
    auto = args.procs == "auto"
    if auto and args.local:
        # A local arm's hosts run here: one per 2/3 CPU is the measured knee.
        auto, args.procs = False, "0"
    procs = 2 if auto else int(args.procs) or work_queue.default_workers()
    if procs > 1 and args.out is None:
        ap.error("--procs needs --out")
    if auto and args.proc is None:
        return _launch_auto(args, sys.argv[1:] if argv is None else argv)
    if not args.local and not auto and len(args.url.split(",")) > procs:
        ap.error("every gateway shard in --url needs a process: --procs >= the number of URLs")
    if procs > 1 and args.proc is None:
        return _launch(args, procs, sys.argv[1:] if argv is None else argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # The referee keeps its dice: the mirror cannot carry the world's RNG, so a
    # random roll it predicts differently is expected, not a bug. OBSERVE
    # re-seeds the fight from the observation instead of aborting the run.
    os.environ.setdefault("STS2_MIRROR_OBSERVE", "1")
    # A blind mirror diverges at most decisions: each process logs them next
    # to --out, capped (combat_mirror.LOG_MAX_ENV), not to one shared file.
    if args.out is not None:
        os.environ.setdefault(
            "STS2_MIRROR_LOG",
            str(
                args.out.with_name(args.out.name + ".logs")
                / f"mirror_divergences.{os.getpid()}.jsonl"
            ),
        )
        os.environ.setdefault("STS2_MIRROR_LOG_MAX_MB", "64")
    # Every arm plays the game's decisions: a keyed host has the game modes on
    # regardless, an unkeyed --local one gets them here, and the mirror reads
    # the turn-start one (GH #1998).
    apply_game_modes()

    mcts_cfg = RecommendConfig(
        character=args.character, hidden_info="beliefdraw", c_puct=2.5, draw_widening_c=2.0
    )
    ppo = PpoPolicyCache(args.model)
    # Processes sharing the gateway's worker slots wait for one to free up.
    urls = args.url.split(",")
    url = urls[(args.proc or 0) % len(urls)]
    progress = None
    if args.proc is not None and args.out is not None:
        progress = _ctl(args.out) / f"progress.{args.proc}"
        progress.parent.mkdir(parents=True, exist_ok=True)
    bench = (
        None
        if args.local
        else _CountingBench(url, args.token, wait_for_slot=3600.0, progress=progress)
    )
    version = os.environ.get("STS2_GAME_VERSION", "v0.111.0")
    instinct = (
        InstinctPolicy(args.character, args.ascension, version, weights=args.instinct_weights)
        if args.instinct
        else None
    )
    indices: Any = range(args.episodes)
    if args.proc is not None:
        played = _played(args.out)
        # Over a sharded gateway, shard s hands out episode numbers s, s + S, ...
        # in start order, so its processes take the indices that are s mod S:
        # each shard plays its share and the shards' numbers make up 0..n-1.
        shard = args.proc % len(urls)
        mine = [i for i in indices if i % len(urls) == shard]
        stop_flag = _ctl(args.out) / f"stop.{args.proc}"
        indices = work_queue.jobs(
            _claims(args.out), mine, lambda i: i in played, stop=stop_flag.exists
        )
    for i in indices:
        seed = args.seed_base + i
        if bench is not None:
            game: Any = RefereeGame(bench, game_mode=args.game_mode)
        elif args.paired_season_key:
            game = KeyedLocalGame(
                bytes.fromhex(args.paired_season_key),
                args.paired_agent,
                args.seed_base + i,
                game_mode=args.game_mode,
            )
        else:
            game = None
        if instinct is not None:
            instinct.new_run()
        part = _start_row_dump(args.row_dump_dir, i)
        outcome = play_one_headless_session(
            random.Random(seed),
            run_index=i,
            character=args.character,
            seed=seed,
            mcts_cfg=mcts_cfg,
            ppo_policies=ppo,
            sims_regular=args.sims_regular,
            sims_boss=args.sims_boss,
            max_run_seconds=args.max_run_seconds,
            ascension=args.ascension,
            game=game,
            instinct=instinct,
        )
        row = {
            "index": i,
            "arm": "referee" if bench is not None else "local",
            "agent": "instinct" if instinct is not None else "search",
            "episode_id": None if game is None else game.episode_id,
            "seed": seed if game is None else None,
            "status": getattr(game, "status", None),
            "result": outcome.result,
            "act": outcome.act,
            "floor": outcome.floor,
            "decisions": outcome.decisions,
            "fallbacks": outcome.fallback_count,
            "error": outcome.error,
            "receipt": getattr(game, "fingerprint", None),
            "mirror": {
                k: (outcome.mirror_stats or {}).get(k) for k in ("reconciles", "desyncs", "tainted")
            },
            "seconds": round(outcome.duration_s, 1),
            "instinct_misses": dict(instinct.unavailable) if instinct is not None else None,
        }
        _finish_row_dump(part, args.row_dump_dir, row)
        print(json.dumps(row), flush=True)
        if args.out:
            with open(args.out, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
