"""The shipped mod's advisor session in the host, replayed through the mirror (GH #2213).

The live advisor keeps a mirror of each fight: it builds the engine's fight
from the mod's first board, applies every action the mod reports, and checks
each later board against what the mirror predicts (``AdvisorMirror``). A
desync means the mod's board, its action reports or the engine disagree with
the game. The #62 report found 78 such boards in one Silent session; the live
game was the only place they showed.

This module finds them without the game. It builds the mod (``build_mod``),
hosts it in the headless C# host (``mod_host``: the mod's BridgeServer, its
Advisor mode, its timers; ``src/Sts2Headless/ModInHost.cs``), plays seeded
fights with a random driver (``record_session``), and records every message
the mod sends, in the ``realgame_advisor --record-requests`` format. Then it
replays them as the live advisor does (``replay``):

- each combat ``advice_request`` through ``realgame_adapter.combat_wire``
  into ``AdvisorMirror.on_combat_board``;
- each ``human_action`` into ``AdvisorMirror.on_world_action``;
- each in-combat ``card_select`` (the host describes its open pick to the
  mod's screen describer) into ``AdvisorMirror.answer_card_select``, which
  forks the mirror onto the pick from the request's embedded board.

The report counts desyncs by field path, mirror drops, ``card_select``
answers and declines, and adapter errors. Recorded real sessions replay the
same way (``replay_corpus``), so a desync seen live becomes a fixture.

Not modelled: frame timing, and the screens the host has no node tree for
(map, rewards, shop, events).

Usage::

    python python/mod_host_drift.py sweep --seeds 8 --out logs/mod-host-drift
    python python/mod_host_drift.py replay CORPUS.jsonl [...]
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import gzip
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sts2_client
from realgame_adapter import character_display_name, combat_wire, run_ascension
from realgame_advisor_mirror import AdvisorMirror
from sts2_client import Game
from sts2_hint.recommender import RecommendConfig

REPO = Path(__file__).resolve().parents[2]
MOD_BUILD = REPO / "spire-mentor-mod" / "tests" / "compile" / "build_mod.sh"

#: Per character, the cards that open a pick in combat (from the v0.111.0
#: decomp's card pools: each calls ``CardSelectCmd.From…``), added to the
#: starter deck so the sweep plays every kind of in-combat select.
PICK_CARDS: dict[str, list[str]] = {
    "Ironclad": ["TRUE_GRIT", "BURNING_PACT", "HEADBUTT", "ARMAMENTS"],
    "Silent": ["SURVIVOR", "ACROBATICS", "PREPARED", "DAGGER_THROW", "HIDDEN_DAGGERS"],
    "Defect": ["HOLOGRAM", "SCAVENGE"],
    "Regent": ["GLIMMER", "PHOTON_CUT", "DECISIONS_DECISIONS"],
    "Necrobinder": ["DREDGE", "CLEANSE", "SEANCE", "GRAVEBLAST"],
}

#: The #62 shape: Shiv makers, Phantom Blades, Mad Science with riders, Art
#: of War, Ring of the Snake. The system before #2216-#2218 desynced on it.
SILENT_62_DECK: list[Any] = [
    "PHANTOM_BLADES",
    "BLADE_DANCE",
    "BLADE_DANCE",
    "CLOAK_AND_DAGGER",
    {"id": "MAD_SCIENCE", "props": {"TinkerTimeType": "Attack", "TinkerTimeRider": "Violence"}},
    {"id": "MAD_SCIENCE", "props": {"TinkerTimeType": "Skill", "TinkerTimeRider": "Energized"}},
    "STRIKE_SILENT",
    "STRIKE_SILENT",
    "DEFEND_SILENT",
    "DEFEND_SILENT",
    "NEUTRALIZE",
    "SURVIVOR",
]
SILENT_62_RELICS = ["RING_OF_THE_SNAKE", "ART_OF_WAR"]


#: Human-style scenarios (GH #2212): potions to drink at off-plan moments,
#: rotated per seed. Fire Potion aims (and can land a killing blow); Attack
#: Potion opens a generated choose-a-card; Gambler's Brew a free multi-card
#: discard; Liquid Memories a discard-pile pick; Touch of Insanity a hand pick.
HUMAN_POTIONS: list[list[str]] = [
    ["FIRE_POTION", "ATTACK_POTION", "GAMBLERS_BREW"],
    ["LIQUID_MEMORIES", "TOUCH_OF_INSANITY", "BLOCK_POTION"],
]


def human_extras(character: str) -> list[str]:
    """Copies of the basics that differ only by enchantment amount (GH #2212).

    The play report and the pick row name a card by id and enchantment
    amount, so these test that the mirror tells the copies apart.
    """
    c = character.upper()
    return [f"STRIKE_{c}@SHARP:1", f"STRIKE_{c}@SHARP:3", f"DEFEND_{c}@NIMBLE:2"]


class ModUnavailable(RuntimeError):
    """The mod cannot be built here (no game binaries to compile against)."""


@dataclass(frozen=True)
class Scenario:
    """One recorded fight: who, which seed, which deck and relics."""

    character: str
    seed: str
    deck: list[Any] | None = None
    relics: list[str] | None = None
    room: str = "monster"
    #: Human-style (GH #2212): enchanted copies and potions on top of the
    #: pick deck, and the driver drinks potions at random moments.
    human: bool = False

    @property
    def name(self) -> str:
        return f"{self.character}-{'h' if self.human else ''}{self.seed}"


def build_mod(version: str = sts2_client.GAME_VERSION) -> Path:
    """Build ``SpireMentor.dll`` for ``version``; return the DLL in a dir with BaseLib.

    The mod is compiled against the game's own ``sts2.dll``
    (``sts2_binaries/``, gitignored; ``build_mod.sh``), so a box without it
    raises :class:`ModUnavailable`. BaseLib is the compile stub, which is all
    the mod touches in the host.
    """
    proc = subprocess.run(
        ["bash", str(MOD_BUILD), version],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        tail = (proc.stdout + proc.stderr)[-2000:]
        if "no game sts2.dll" in tail or "no 0Harmony.dll" in tail:
            raise ModUnavailable(tail.strip().splitlines()[-1])
        raise RuntimeError(f"build_mod.sh {version} failed:\n{tail}")
    build = MOD_BUILD.parent / ".build" / version
    staged = build / "hosted"
    staged.mkdir(exist_ok=True)
    shutil.copy2(build / "mod" / "SpireMentor.dll", staged / "SpireMentor.dll")
    shutil.copy2(build / "baselib-stub" / "BaseLib.dll", staged / "BaseLib.dll")
    return staged / "SpireMentor.dll"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _BridgeReader:
    """The advisor's end of the mod's bridge: collects every message it sends."""

    def __init__(self, port: int) -> None:
        self.messages: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self._sock.settimeout(None)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        buf = b""
        while True:
            try:
                chunk = self._sock.recv(65536)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line.strip():
                    with self._lock:
                        self.messages.append(json.loads(line))

    def count(self) -> int:
        with self._lock:
            return len(self.messages)

    def wait_quiet(self, quiet_s: float = 0.05, max_s: float = 2.0) -> None:
        """Wait until no message has arrived for ``quiet_s`` (the mod flushed)."""
        deadline = time.monotonic() + max_s
        last = self.count()
        while time.monotonic() < deadline:
            time.sleep(quiet_s)
            now = self.count()
            if now == last:
                return
            last = now

    def close(self) -> list[dict[str, Any]]:
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        self._sock.close()
        self._thread.join(timeout=2)
        with self._lock:
            return list(self.messages)


def _ok(reply: dict[str, Any], what: str) -> dict[str, Any]:
    if reply.get("type") == "error":
        raise RuntimeError(f"{what}: {reply.get('code')}: {reply.get('message')}")
    return reply


def record_session(sc: Scenario, mod_dll: Path, max_steps: int = 120) -> list[dict[str, Any]]:
    """Play one seeded fight with the mod hosted; return every message it sent.

    The driver plays the way a person can (GH #2212): a random legal action,
    so any copy of a card, any target, an end turn (15% of the time) and a
    potion (20% of the time, when one can be drunk) wherever the advice was
    elsewhere; at each card select a random legal set, picked in a random
    order. After each step it runs the mod's queued timers (``mod_pump``),
    as frames would, so its debounced requests and retries go out before the
    next step. Nothing answers the mod's advice requests while it plays.
    """
    rng = random.Random(f"{sc.character}|{sc.seed}")
    # The host reads the DLL's path at spawn; Game copies the environment.
    # A watched session never uses the oracle cache: the cache keys on the
    # mod's path, not its bytes, and a cached replay would run no mod at all.
    prev = os.environ.get("STS2_MOD_DLL")
    os.environ["STS2_MOD_DLL"] = str(mod_dll)
    try:
        g = Game(watch_stderr=r"\[SpireMentor\]")
    finally:
        if prev is None:
            os.environ.pop("STS2_MOD_DLL", None)
        else:
            os.environ["STS2_MOD_DLL"] = prev
    reader: _BridgeReader | None = None
    try:
        st = g.start(character=sc.character, seed=sc.seed)
        deck = sc.deck
        if deck is None:
            start_deck = [str(c["id"]).removeprefix("CARD.") for c in st["player"]["deck"]]
            deck = start_deck + PICK_CARDS.get(sc.character, [])
            if sc.human:
                deck = deck + human_extras(sc.character)
        kw: dict[str, Any] = {"deck": deck}
        if sc.relics:
            kw["relics"] = sc.relics
        if sc.human:
            kw["potions"] = HUMAN_POTIONS[rng.randrange(len(HUMAN_POTIONS))]
        _ok(g.set_player(**kw), "set_player")
        port = _free_port()
        _ok(g.send({"cmd": "mod_host", "port": port}), "mod_host")
        reader = _BridgeReader(port)
        _ok(g.send({"cmd": "mod_mode", "mode": "Advisor"}), "mod_mode")

        def settle() -> None:
            for _ in range(8):
                if _ok(g.send({"cmd": "mod_pump"}), "mod_pump").get("ran", 0) == 0:
                    break
            assert reader is not None
            reader.wait_quiet()

        st = g.enter_room(sc.room)
        settle()
        for _ in range(max_steps):
            decision = st.get("decision")
            if decision == "card_select":
                n = len(st.get("cards") or [])
                lo = int(st.get("min_select") or 0)
                hi = min(int(st.get("max_select") or 0), n)
                k = rng.randint(min(lo, hi), hi)
                # In the order a person might click them: the first pick of
                # a two-card picker is not always the leftmost.
                picks = rng.sample(range(n), k)
                st = g.select_cards(",".join(map(str, picks))) if picks else g.skip_select()
            elif decision == "combat_play":
                acts = g.legal_actions()["actions"]
                potions = [x for x in acts if x["action"] == "use_potion"]
                if potions and rng.random() < 0.2:
                    a = dict(rng.choice(potions))
                elif rng.random() < 0.85 or len(acts) == 1:
                    a = dict(rng.choice(acts))
                else:
                    a = {"action": "end_turn"}
                st = g.act(a.pop("action"), **a)
            else:
                break
            settle()
    finally:
        messages = reader.close() if reader is not None else []
        g.proc.kill()
    return messages


@dataclass
class DriftReport:
    """What the mirror made of one or more sessions."""

    sessions: int = 0
    stats: collections.Counter[str] = field(default_factory=collections.Counter)
    desync_paths: collections.Counter[str] = field(default_factory=collections.Counter)
    declines: collections.Counter[str] = field(default_factory=collections.Counter)
    card_selects: collections.Counter[str] = field(default_factory=collections.Counter)
    errors: collections.Counter[str] = field(default_factory=collections.Counter)
    #: Desyncs by kind (:func:`desync_kind`): the pick they follow and the
    #: fields that diverged.
    kinds: collections.Counter[str] = field(default_factory=collections.Counter)
    #: Per session, the desyncs and errors it had (only those that had any).
    bad_sessions: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def desyncs(self) -> int:
        return int(self.stats.get("desyncs", 0))

    @property
    def unknown_kinds(self) -> dict[str, int]:
        """Desync kinds no open issue covers: findings."""
        return {k: n for k, n in self.kinds.items() if known_issue(k) is None}

    @property
    def known(self) -> dict[int, int]:
        """Desyncs per open issue that covers them."""
        out: collections.Counter[int] = collections.Counter()
        for k, n in self.kinds.items():
            issue = known_issue(k)
            if issue is not None:
                out[issue] += n
        return dict(out)

    @property
    def clean(self) -> bool:
        """No desync of a new kind, no adapter error, no unanswered in-combat select."""
        return (
            not self.unknown_kinds
            and not self.errors
            and self.card_selects.get("declined", 0) == 0
            and self.card_selects.get("error", 0) == 0
        )

    def add(self, other: DriftReport) -> None:
        self.sessions += other.sessions
        for mine, theirs in (
            (self.stats, other.stats),
            (self.desync_paths, other.desync_paths),
            (self.declines, other.declines),
            (self.card_selects, other.card_selects),
            (self.errors, other.errors),
            (self.kinds, other.kinds),
        ):
            mine.update(theirs)
        self.bad_sessions.update(other.bad_sessions)

    def to_json(self) -> dict[str, Any]:
        return {
            "sessions": self.sessions,
            "clean": self.clean,
            "stats": dict(self.stats),
            "desync_paths": dict(self.desync_paths.most_common()),
            "declines": dict(self.declines),
            "card_selects": dict(self.card_selects),
            "errors": dict(self.errors.most_common()),
            "kinds": dict(self.kinds.most_common()),
            "unknown_kinds": self.unknown_kinds,
            "known_issues": {f"#{i}": n for i, n in self.known.items()},
            "bad_sessions": self.bad_sessions,
        }

    def summary(self) -> str:
        lines = [
            f"sessions {self.sessions}  clean={self.clean}  stats {dict(self.stats)}",
            f"card_select {dict(self.card_selects)}",
        ]
        if self.declines:
            lines.append(f"declines {dict(self.declines)}")
        lines += [f"  ERROR x{n}: {e}" for e, n in self.errors.most_common()]
        lines += [f"  {n:5d}  {p}" for p, n in self.desync_paths.most_common()]
        for k, n in self.kinds.most_common():
            issue = known_issue(k)
            lines.append(f"  {n:5d}  {'#' + str(issue) if issue else 'NEW  '}  {k}")
        lines += [f"  bad session {k}: {v}" for k, v in sorted(self.bad_sessions.items())]
        return "\n".join(lines)


def _board_of(msg: dict[str, Any]) -> dict[str, Any]:
    board = {**msg, "type": "combat_action"}
    board.setdefault("game_version", sts2_client.GAME_VERSION)
    return board


def _wire(board: dict[str, Any]) -> dict[str, Any]:
    run_state = board.get("run_state") or {}
    return combat_wire(
        board,
        character=character_display_name(run_state.get("character")),
        ascension=run_ascension(run_state),
    )


def desync_kind(after_pick: str | None, paths: list[str]) -> str:
    """A desync's kind: the in-combat pick it follows, and the fields that diverged.

    ``after_pick`` is ``<entry point>/<prompt>:<source model>`` of the
    ``card_select`` whose pick the board is the first to show
    (``FromHand/TO_EXHAUST:BURNING_PACT``), or
    None. :func:`known_issue` maps a known kind to the issue that tracks it.
    """
    return f"{'after_pick:' + after_pick if after_pick else 'no_pick'} {','.join(sorted(paths))}"


# An open issue's desync kinds: (kind prefix, issue). Add a rule when a sweep
# finds a kind an issue is filed for; drop it when the issue is fixed, so the
# sweep fails if the kind comes back. #2224 and #2226 were fixed by following
# every in-combat pick (`advisor_mirror.rs` `picked_cards`).
KNOWN_KINDS: list[tuple[str, int]] = []


def known_issue(kind: str) -> int | None:
    """The open issue a desync kind is, or None for a new kind (a finding)."""
    return next((issue for prefix, issue in KNOWN_KINDS if kind.startswith(prefix)), None)


def replay(
    messages: list[dict[str, Any]],
    name: str = "session",
    card_select_sims: int = 16,
    log_path: str | None = None,
) -> DriftReport:
    """Feed one session's messages to a fresh mirror, as the live advisor does."""
    rep = DriftReport(sessions=1)
    mirror = AdvisorMirror(
        RecommendConfig(sims=card_select_sims, threads=1),
        enabled=True,
        log_path=log_path or os.devnull,
    )
    after_pick: str | None = None
    for msg in messages:
        kind, advice_for = msg.get("type"), msg.get("advice_for")
        if kind == "advice_request" and advice_for == "combat_action":
            board = _board_of(msg)
            before = dict(mirror.desync_paths)
            try:
                mirror.on_combat_board(_wire(board), board)
            except Exception as ex:  # an adapter error is a finding, not a crash
                rep.errors[f"board: {type(ex).__name__}: {str(ex)[:160]}"] += 1
            after = mirror.desync_paths
            paths = [p for p, n in after.items() if n > before.get(p, 0)]
            if paths:
                rep.kinds[desync_kind(after_pick, paths)] += 1
            after_pick = None
        elif kind == "advice_request" and advice_for == "card_select":
            if not msg.get("combat"):
                rep.card_selects["deck_screen"] += 1
                continue
            after_pick = (
                f"{msg.get('source') or '?'}/{msg.get('prompt_key') or '?'}"
                f":{msg.get('source_model') or '?'}"
            )
            run_state = msg.get("run_state") or {}
            cfg = RecommendConfig(
                sims=card_select_sims,
                threads=1,
                character=character_display_name(run_state.get("character")),
                ascension=run_ascension(run_state),
            )
            try:
                answer = mirror.answer_card_select(
                    {**msg, "game_version": msg.get("game_version") or sts2_client.GAME_VERSION},
                    cfg,
                    card_select_sims,
                )
            except Exception as ex:
                rep.card_selects["error"] += 1
                rep.errors[f"card_select: {type(ex).__name__}: {str(ex)[:160]}"] += 1
                continue
            rep.card_selects["answered" if answer is not None else "declined"] += 1
        elif kind == "human_action":
            mirror.on_world_action(msg)
    rep.stats.update(mirror.stats)
    rep.desync_paths.update(mirror.desync_paths)
    rep.declines.update(mirror.declines)
    bad = {"desyncs": rep.desyncs, "errors": sum(rep.errors.values())}
    bad["card_select_declined"] = rep.card_selects.get("declined", 0)
    if any(bad.values()):
        rep.bad_sessions[name] = bad
    return rep


def replay_corpus(path: Path, card_select_sims: int = 16) -> DriftReport:
    """Replay a recorded ``--record-requests`` corpus (one message per line).

    The shipped advisor records every live session to
    ``<app data>/logs/requests/`` and gzips the earlier ones (GH #2214);
    ``.gz`` reads the same.
    """
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as f:
        messages = [json.loads(line) for line in f if line.strip()]
    return replay(messages, name=path.name, card_select_sims=card_select_sims)


def scenarios(characters: list[str], seeds: int, first_seed: int = 1) -> list[Scenario]:
    """Per seed, each character's pick deck, its human-style variant, and the #62 deck."""
    out: list[Scenario] = []
    for i in range(first_seed, first_seed + seeds):
        rooms = ("monster", "monster", "elite")
        out += [Scenario(c, str(i), room=rooms[i % 3]) for c in characters]
        out += [Scenario(c, str(i), room=rooms[(i + 1) % 3], human=True) for c in characters]
        if "Silent" in characters:
            out.append(Scenario("Silent", f"62-{i}", SILENT_62_DECK, SILENT_62_RELICS))
    return out


def sweep(
    scs: list[Scenario],
    mod_dll: Path,
    out_dir: Path | None = None,
    card_select_sims: int = 16,
) -> DriftReport:
    """Record and replay every scenario; write each corpus to ``out_dir``."""
    total = DriftReport()
    for sc in scs:
        messages = record_session(sc, mod_dll)
        log = None
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            with (out_dir / f"{sc.name}.jsonl").open("w", encoding="utf-8") as f:
                f.writelines(json.dumps(m) + "\n" for m in messages)
            log = str(out_dir / f"{sc.name}.mirror.log")
        rep = replay(messages, name=sc.name, card_select_sims=card_select_sims, log_path=log)
        total.add(rep)
        print(
            f"{sc.name}: {len(messages)} msgs, {dict(rep.stats)}, select {dict(rep.card_selects)}",
            flush=True,
        )
    return total


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sw = sub.add_parser("sweep", help="record and replay hosted-mod sessions")
    sw.add_argument("--characters", default=",".join(PICK_CARDS))
    sw.add_argument("--seeds", type=int, default=8)
    sw.add_argument("--first-seed", type=int, default=1)
    sw.add_argument("--out", type=Path, default=None, help="write corpora + report here")
    sw.add_argument("--sims", type=int, default=16, help="card_select search sims")
    sw.add_argument("--mod-dll", type=Path, default=None, help="skip the build, host this DLL")
    rp = sub.add_parser("replay", help="replay recorded corpora through the mirror")
    rp.add_argument("corpora", nargs="+", type=Path)
    rp.add_argument("--sims", type=int, default=16)
    args = ap.parse_args(argv)

    if args.cmd == "replay":
        total = DriftReport()
        for p in args.corpora:
            total.add(replay_corpus(p, args.sims))
    else:
        mod_dll = args.mod_dll or build_mod()
        scs = scenarios(args.characters.split(","), args.seeds, args.first_seed)
        total = sweep(scs, mod_dll, args.out, args.sims)
        if args.out is not None:
            (args.out / "report.json").write_text(
                json.dumps(total.to_json(), indent=2), encoding="utf-8"
            )
    print(total.summary())
    return 0 if total.clean else 1


if __name__ == "__main__":
    sys.exit(main())
