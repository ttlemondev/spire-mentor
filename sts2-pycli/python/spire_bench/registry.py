"""The registry: who may play, kept in the gateway's state directory.

The operator invites an author; the author registers an agent with the invite
and gets its token (``POST /v0/register``)::

    just bench-invite bench.json alice            # prints the invite code, once
    just bench-register <url> <invite> my-agent   # the author: prints the token, once

``<state_dir>/registry.jsonl`` is an append-only log of four kinds of row::

    {"type": "invite", "code_sha256": ..., "account": "alice", "agents": 1}
    {"type": "agent",  "agent_id": "my-agent", "account": "alice",
     "invite_sha256": ..., "token_sha256": ...}
    {"type": "token",  "agent_id": "my-agent", "token_sha256": ...}
    {"type": "revoke", "agent_id": "my-agent"}

It holds no secret: an invite code and a token are stored as their sha256
(both are long random strings, so a plain hash is enough), and each is shown
once, when it is made. It holds no address either: an account is a label the
operator picks.

**What an invite buys.** An account, and ``agents`` agents on it (one unless
the operator says more). A season's episode count is per agent, character and
ascension, so every further agent is a further set of tries.

**An agent id is for good.** It is in every episode's id, its transcript's
name and its key (``spire_bench.keys``). So it is unique, it never changes,
and a revoked agent keeps it: nobody can register it again and play that
agent's episodes a second time.

The gateway registers; the operator's commands write rows beside it, and the
gateway reads them when the file has changed (:meth:`Registry.refresh`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any

FILE = "registry.jsonl"
#: Lowercase letters, digits and inner hyphens, 2 to 32 characters.
#: Held to the whole string (``fullmatch``): ``$`` would let a trailing
#: newline through, and "ab\n" would be a second agent that prints as "ab".
AGENT_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30})[a-z0-9]")
#: An account is the operator's label for an author, not an address.
ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
INVITE_PREFIX, TOKEN_PREFIX = "sbi_", "sbt_"


class RegistryError(ValueError):
    """A registration the registry refuses. ``status`` is the HTTP status the
    gateway answers with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _sha(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class Registry:
    """The invites, the agents and their tokens, read from the log."""

    def __init__(self, path: Path, reserved: tuple[str, ...] | list[str] = ()) -> None:
        self.path = path
        #: Agent ids the operator's config holds: nobody registers them.
        self.reserved = {a.lower() for a in reserved}
        self._seen: tuple[int, int] | None = None
        #: Why the log could not be read, while it cannot: nothing is written
        #: to a log this process does not understand.
        self.broken: str | None = None
        self.invites: dict[str, dict[str, Any]] = {}
        self.agents: dict[str, dict[str, Any]] = {}
        self._tokens: dict[str, str] = {}
        self._load()

    # ── the log ─────────────────────────────────────────────────────────────
    def _stat(self) -> tuple[int, int] | None:
        """The log's size and time, None when there is none, and (-1, -1)
        when it cannot be looked at: the read that follows says why."""
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        except OSError:
            return (-1, -1)
        return (st.st_size, st.st_mtime_ns)

    def _load(self) -> None:
        """Read the whole log. One that cannot be read leaves what was read
        before in place and raises: the registry is ``broken`` until the file
        changes again."""
        seen = self._stat()
        invites: dict[str, dict[str, Any]] = {}
        agents: dict[str, dict[str, Any]] = {}
        tokens: dict[str, str] = {}
        number = 0
        try:
            if seen is not None:
                # Read as bytes and decoded a line at a time: text mode decodes
                # a block ahead, and would name the wrong line for one that
                # is not UTF-8.
                with open(self.path, "rb") as fh:
                    for number, raw in enumerate(fh, 1):
                        line = raw.decode("utf-8")
                        if line.strip():
                            self._apply(json.loads(line), invites, agents, tokens)
        except (OSError, ValueError, KeyError, TypeError) as e:
            # A file that cannot be opened is as unreadable as a bad row.
            what = "cannot be read" if isinstance(e, OSError) else "is not a registry row"
            where = f"line {number} {what}" if number else what
            self._seen = seen
            self.broken = f"{self.path}: {where} ({e!r})"
            raise RegistryError(503, self.broken) from e
        self.invites, self.agents, self._tokens = invites, agents, tokens
        self._seen, self.broken = seen, None

    @staticmethod
    def _apply(
        row: dict[str, Any],
        invites: dict[str, dict[str, Any]],
        agents: dict[str, dict[str, Any]],
        tokens: dict[str, str],
    ) -> None:
        kind = row["type"]
        if kind == "invite":
            invites[row["code_sha256"]] = {
                "account": row["account"],
                "agents": int(row["agents"]),
                "used": 0,
            }
        elif kind == "agent":
            if row["agent_id"] in agents:
                return
            agents[row["agent_id"]] = {
                "account": row["account"],
                "token_sha256": row["token_sha256"],
                "revoked": False,
            }
            tokens[row["token_sha256"]] = row["agent_id"]
            invite = invites.get(row.get("invite_sha256", ""))
            if invite is not None:
                invite["used"] += 1
        elif kind in ("token", "revoke"):
            agent = agents[row["agent_id"]]
            tokens.pop(agent["token_sha256"], None)
            if kind == "token":
                agent["token_sha256"], agent["revoked"] = row["token_sha256"], False
                tokens[row["token_sha256"]] = row["agent_id"]
            else:
                agent["token_sha256"], agent["revoked"] = "", True
        else:
            raise ValueError(f"unknown row type {kind!r}")

    def _append(self, row: dict[str, Any]) -> None:
        """Write one row and take it in. The log may have grown since it was
        read, so read it again first: a row is decided on what is there."""
        if self.broken:
            raise RegistryError(503, self.broken)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({**row, "t": time.time()}, sort_keys=True) + "\n")
        self._load()

    def refresh(self) -> None:
        """Read the log again when it changed on disk (an operator's command
        wrote to it)."""
        if self._stat() != self._seen:
            self._load()
        elif self.broken:
            raise RegistryError(503, self.broken)

    # ── the operator ────────────────────────────────────────────────────────
    def mint_invite(self, account: str, agents: int = 1) -> str:
        """A new invite code for ``account``, good for ``agents`` agents."""
        if not ACCOUNT.fullmatch(account):
            raise RegistryError(
                400, "an account is a label of letters, digits, '.', '_' and '-': not an address"
            )
        if agents < 1:
            raise RegistryError(400, "an invite is for at least one agent")
        code = INVITE_PREFIX + secrets.token_urlsafe(16)
        self._append(
            {"type": "invite", "code_sha256": _sha(code), "account": account, "agents": agents}
        )
        return code

    def new_token(self, agent_id: str) -> str:
        """A new token for a registered agent; the one before stops working."""
        self.refresh()
        if agent_id not in self.agents:
            raise RegistryError(404, f"no registered agent {agent_id}")
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._append({"type": "token", "agent_id": agent_id, "token_sha256": _sha(token)})
        return token

    def revoke(self, agent_id: str) -> None:
        """Take the agent's token away. Its id and its episodes stay."""
        self.refresh()
        if agent_id not in self.agents:
            raise RegistryError(404, f"no registered agent {agent_id}")
        self._append({"type": "revoke", "agent_id": agent_id})

    # ── the gateway ─────────────────────────────────────────────────────────
    def register(self, invite: str, agent_id: str) -> str:
        """Register ``agent_id`` on the invite's account; the agent's token."""
        self.refresh()
        slot = self.invites.get(_sha(invite)) if isinstance(invite, str) else None
        if slot is None:
            raise RegistryError(403, "unknown invite")
        if not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id):
            raise RegistryError(
                400,
                "an agent id is 2 to 32 lowercase letters, digits and hyphens, "
                "and starts and ends with a letter or a digit",
            )
        if agent_id in self.agents or agent_id in self.reserved:
            raise RegistryError(409, f"the agent id {agent_id} is taken")
        if slot["used"] >= slot["agents"]:
            raise RegistryError(
                403,
                f"this invite is for {slot['agents']} agent(s), and all are registered: "
                "ask the operator for another",
            )
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._append(
            {
                "type": "agent",
                "agent_id": agent_id,
                "account": slot["account"],
                "invite_sha256": _sha(invite),
                "token_sha256": _sha(token),
            }
        )
        return token

    def agent_for(self, token: str) -> str | None:
        """The agent a token belongs to, or None."""
        return self._tokens.get(_sha(token)) if token else None


def state_dir(config: Path) -> Path:
    """The state directory a gateway config (``bench.json``) names."""
    raw = json.loads(config.read_text(encoding="utf-8"))
    return Path(raw.get("state_dir", "bench-state"))


def main() -> int:
    ap = argparse.ArgumentParser(description="Spire Bench registry: the operator's commands.")
    ap.add_argument("config", type=Path, help="the gateway's bench.json")
    sub = ap.add_subparsers(dest="command", required=True)
    invite = sub.add_parser("invite", help="a new invite code for an account")
    invite.add_argument("account", help="your label for the author (not an address)")
    invite.add_argument("--agents", type=int, default=1, help="agents the invite is good for")
    token = sub.add_parser("token", help="a new token for an agent; the old one stops working")
    token.add_argument("agent_id")
    revoke = sub.add_parser("revoke", help="take an agent's token away")
    revoke.add_argument("agent_id")
    sub.add_parser("list", help="the accounts and their agents")
    args = ap.parse_args()
    raw = json.loads(args.config.read_text(encoding="utf-8"))
    try:
        registry = Registry(state_dir(args.config) / FILE, list(raw.get("agents", {}).values()))
        if args.command == "invite":
            code = registry.mint_invite(args.account, args.agents)
            print(code)
        elif args.command == "token":
            print(registry.new_token(args.agent_id))
        elif args.command == "revoke":
            registry.revoke(args.agent_id)
            print(f"{args.agent_id}: revoked")
        else:
            for row in registry.invites.values():
                print(f"invite  {row['account']}: {row['used']} of {row['agents']} agent(s)")
            for agent_id, row in registry.agents.items():
                state = "revoked" if row["revoked"] else "active"
                print(f"agent   {agent_id} ({row['account']}): {state}")
    except RegistryError as e:
        raise SystemExit(f"bench-registry: {e}") from e
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
