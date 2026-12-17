"""An author's commands: register an agent, and send its entry.

    just bench-register <url> <invite> my-agent        # from sts2-pycli/
    export SPIRE_BENCH_TOKEN=<the token it printed>
    just bench-entry <url> profile.json
    just bench-entry <url> --card card.json --character Regent --ascension 10
    just bench-entry <url>                             # what the gateway holds

The invite comes from the season's operator. The token is printed once: the
gateway keeps only its hash, so a lost token is a new one from the operator.
Commands that need the token read it from ``SPIRE_BENCH_TOKEN`` (or
``--token``; the environment keeps it out of the shell's history).

``profile.json`` is the entry's profile::

    {"name": "Instinct", "author": "...", "url": "https://...",
     "kind": "adapter",                      (or "direct")
     "about": "...", "compute": "..."}

``kind`` says how the agent decides: ``direct`` from the view, ``adapter`` by
rebuilding the game in its own engine. An adapter sends a fidelity card for
each character and ascension it plays (``spire-bench/ADAPTER-GUIDE.md``,
2.6). Standard library only, like ``spire_bench.client``.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from spire_bench.client import BenchError, SpireBench

TOKEN_ENV = "SPIRE_BENCH_TOKEN"


def _token(args: argparse.Namespace, ap: argparse.ArgumentParser) -> str:
    token = args.token or os.environ.get(TOKEN_ENV, "")
    if not token:
        ap.error(f"set {TOKEN_ENV} to the agent's token (or pass --token)")
    return token


def main() -> int:
    ap = argparse.ArgumentParser(description="Spire Bench: an author's commands.")
    sub = ap.add_subparsers(dest="command", required=True)
    register = sub.add_parser("register", help="register an agent with an invite")
    register.add_argument("url", help="the gateway's address")
    register.add_argument("invite", help="the invite code the operator sent")
    register.add_argument("agent_id", help="2 to 32 lowercase letters, digits and hyphens")
    entry = sub.add_parser("entry", help="show the agent's entry, or send a profile or a card")
    entry.add_argument("url", help="the gateway's address")
    entry.add_argument("profile", nargs="?", type=Path, help="the profile to send, as JSON")
    entry.add_argument("--card", type=Path, help="a fidelity card to send (--json of the script)")
    entry.add_argument("--character", help="the card's character")
    entry.add_argument("--ascension", type=int, help="the card's ascension")
    entry.add_argument("--game-mode", default="standard", help="the card's game mode")
    entry.add_argument("--token", help=f"the agent's token (default: ${TOKEN_ENV})")
    args = ap.parse_args()
    try:
        if args.command == "register":
            bench = SpireBench(args.url, "")
            token = bench.register(args.invite, args.agent_id)
            print(f"{args.agent_id} is registered. Its token, shown this once:")
            print(token)
            return 0
        bench = SpireBench(args.url, _token(args, ap))
        if args.profile is not None:
            bench.put_entry(json.loads(args.profile.read_text(encoding="utf-8")))
        if args.card is not None:
            if args.character is None or args.ascension is None:
                ap.error("--card needs --character and --ascension")
            card = json.loads(args.card.read_text(encoding="utf-8"))
            bench.put_card(args.character, args.ascension, card, args.game_mode)
        print(json.dumps(bench.entry(), indent=2))
    except BenchError as e:
        raise SystemExit(f"bench: {e}") from e
    except (OSError, ValueError) as e:
        raise SystemExit(f"bench: {e}") from e
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
