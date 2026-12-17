"""The gateway protocol version (``spire-bench/PROTOCOL.md``)."""

# 0.3: a reply's receipt digest is the sha256 of the host's reply line as
# sent, not of a canonical re-encoding (0.2). ``verify`` replays either.
PROTOCOL_VERSION = "0.3"

#: The view contract's version, major.minor: what an observation may carry
#: (``spire-bench/view-schema/``). The host is the source
#: (``RefereeView.ViewVersion``); a worker whose ready line names another
#: version does not start. Minor: a field was added. Major: one was removed,
#: renamed, retyped or changed meaning. A season commits to one version.
VIEW_VERSION = "0.6"

#: The run's game mode. Dread (GH #2153) exists from v0.113.0 and is always an
#: ascension-10 run, as the game's lobby sets it.
STANDARD = "standard"
DREAD = "dread"
GAME_MODES = (STANDARD, DREAD)
DREAD_FROM = "v0.113.0"
DREAD_ASCENSION = 10


def version_key(version: str) -> tuple[int, ...]:
    """``"v0.113.1"`` as ``(0, 113, 1)``, for ordering builds."""
    return tuple(int(x) for x in version.lstrip("v").split(".")[:3])


def modes_for(game_version: str) -> tuple[str, ...]:
    """The game modes a season on ``game_version`` can play."""
    if version_key(game_version) >= version_key(DREAD_FROM):
        return GAME_MODES
    return (STANDARD,)
