"""Entries: what an author declares about an agent, checked and kept.

An entry is a profile and, for an adapter, its fidelity cards::

    {"name": "Instinct", "author": "...", "url": "https://...",
     "kind": "adapter",                      (or "direct")
     "about": "...", "compute": "...",       (both as the author declares)
     "cards": [{"character": "Regent", "ascension": 10, "card": {...}}]}

``kind`` is the mark the plan asks for: a ``direct`` entry decides from the
view, an ``adapter`` entry rebuilds the game in its own engine and decides
there. A card is what ``just bench-fidelity-card --json`` wrote.

Two ways in, one set of checks: the operator's entries file
(``spire_bench.site.load_entries``) and an author's own submission through the
gateway (``PUT /v0/entry``, ``PUT /v0/entry/card``), which :class:`EntryStore`
keeps as ``<state_dir>/entries/<agent id>.json``.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

from spire_bench import fidelity
from spire_bench.protocol import DREAD, DREAD_ASCENSION, GAME_MODES, STANDARD

KINDS = ("direct", "adapter")
CHARACTERS = ("Ironclad", "Silent", "Defect", "Regent", "Necrobinder")
MAX_ASCENSION = 10
#: Longest text an entry may put on a page.
MAX_TEXT = 600
#: The profile's texts, in the order a page shows them.
TEXTS = ("name", "author", "url", "about", "compute")
#: An agent id that can name a file: what :class:`EntryStore` keeps.
_FILE_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class EntryError(ValueError):
    """A profile or a card that would mislead a reader of the page."""


def _text(profile: dict[str, Any], key: str) -> str:
    value = profile.get(key, "")
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise EntryError(f"{key} must be text of at most {MAX_TEXT} characters")
    return value.strip()


def check_profile(agent: str, profile: Any) -> dict[str, Any]:
    """The profile as a page reads it, or :class:`EntryError`."""
    if not isinstance(profile, dict):
        raise EntryError("expected an object")
    kind = profile.get("kind")
    if kind not in KINDS:
        raise EntryError(f"kind must be one of {', '.join(KINDS)}")
    url = _text(profile, "url")
    if url and not re.fullmatch(r"https?://[^\s\"'<>]+", url):
        raise EntryError("url must be an http(s) address")
    return {
        "name": _text(profile, "name") or str(agent),
        "author": _text(profile, "author"),
        "url": url,
        "kind": kind,
        "about": _text(profile, "about"),
        "compute": _text(profile, "compute"),
    }


def check_card(ref: Any, card: Any, budget: float | None = None) -> dict[str, Any]:
    """One fidelity card and what it is a card of, or :class:`EntryError`.

    ``ref`` names the character, the ascension and the game mode; ``card`` is
    held to ``fidelity.check_card`` and to the season's failure ``budget``.
    """
    wrong = fidelity.check_card(card, budget)
    if wrong:
        raise EntryError("; ".join(wrong))
    if not isinstance(ref, dict) or ref.get("character") not in CHARACTERS:
        raise EntryError(f"a card names one of {', '.join(CHARACTERS)}")
    ascension = ref.get("ascension")
    if isinstance(ascension, bool) or not isinstance(ascension, int):
        raise EntryError("a card names its ascension, a whole number")
    if not 0 <= ascension <= MAX_ASCENSION:
        raise EntryError(f"a card's ascension is 0 to {MAX_ASCENSION}")
    game_mode = ref.get("game_mode") or STANDARD
    if game_mode not in GAME_MODES:
        raise EntryError(f"a card's game_mode is one of {', '.join(GAME_MODES)}")
    if game_mode == DREAD and ascension != DREAD_ASCENSION:
        raise EntryError(f"a dread run is ascension {DREAD_ASCENSION}")
    return {
        "character": ref["character"],
        "ascension": ascension,
        "game_mode": game_mode,
        "card": card,
    }


def check_entry(
    agent: str, profile: Any, cards: list[tuple[Any, Any]], budget: float | None = None
) -> dict[str, Any]:
    """A whole entry: the profile and its ``(ref, card)`` pairs."""
    out = check_profile(agent, profile)
    if cards and out["kind"] != "adapter":
        raise EntryError("only an adapter entry has a fidelity card")
    out["cards"] = [check_card(ref, card, budget) for ref, card in cards]
    return out


def _slot(card: dict[str, Any]) -> tuple[str, int, str]:
    return (card["character"], card["ascension"], card["game_mode"])


class EntryStore:
    """The entries authors sent in, one file per agent.

    A file holds the entry as :func:`check_entry` returns it, and is replaced
    whole (written beside, then renamed), so a reader never sees half of one.
    """

    def __init__(self, folder: Path, budget: float | None = None) -> None:
        self.folder = folder
        self.budget = budget
        # A card is checked off the gateway's event loop, so two writes of
        # one entry can overlap: one reads, changes and writes at a time.
        self._writing = threading.Lock()

    def _path(self, agent: str) -> Path:
        if not _FILE_SAFE.fullmatch(agent):
            raise EntryError("this agent id cannot name a file: ask the operator to add the entry")
        return self.folder / f"{agent}.json"

    def get(self, agent: str) -> dict[str, Any] | None:
        """The agent's entry as stored, or None when it sent none."""
        path = self._path(agent)
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _put(self, agent: str, entry: dict[str, Any]) -> dict[str, Any]:
        path = self._path(agent)
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        Path(tmp).replace(path)
        return entry

    def put_profile(self, agent: str, profile: Any) -> dict[str, Any]:
        """Replace the agent's profile and keep its cards."""
        new = check_profile(agent, profile)
        with self._writing:
            cards = (self.get(agent) or {}).get("cards", [])
            if cards and new["kind"] != "adapter":
                raise EntryError(
                    "this entry has fidelity cards, and only an adapter entry has a fidelity card"
                )
            return self._put(agent, {**new, "cards": cards})

    def put_card(self, agent: str, ref: Any, card: Any) -> dict[str, Any]:
        """Add a card, in place of the one for the same character, ascension
        and game mode."""
        # The card's check is the slow part: it runs outside the lock, and
        # only for an entry that can hold a card. The entry is read again
        # under the lock, because its profile may have changed meanwhile.
        self._card_holder(agent)
        new = check_card(ref, card, self.budget)
        with self._writing:
            entry = self._card_holder(agent)
            cards = [c for c in entry["cards"] if _slot(c) != _slot(new)]
            cards.append(new)
            cards.sort(key=_slot)
            return self._put(agent, {**entry, "cards": cards})

    def _card_holder(self, agent: str) -> dict[str, Any]:
        entry = self.get(agent)
        if entry is None:
            raise EntryError("send the entry's profile first (PUT /v0/entry)")
        if entry["kind"] != "adapter":
            raise EntryError("only an adapter entry has a fidelity card")
        return entry

    def all(self) -> dict[str, dict[str, Any]]:
        """Every stored entry, ``{agent id: entry}``."""
        if not self.folder.is_dir():
            return {}
        return {
            p.name.removesuffix(".json"): json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(self.folder.glob("*.json"))
        }
