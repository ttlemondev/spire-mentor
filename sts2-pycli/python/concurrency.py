"""How many agents to run against a gateway: found by measuring, not guessed.

An agent mostly waits (the network round trip, the server's host), so the
count that saturates a server grows with latency: about throughput x time
per decision (Little's law), which nobody knows before they connect.
:class:`AutoConcurrency` finds it the way TCP finds a link's capacity: it
doubles the number of agents while throughput (decisions per second) grows
in proportion, stops at the first step that does not pay (the server, the
gateway or the client's own CPU is saturated, or the gateway is answering
429), keeps the best count it saw, and probes 25% higher now and then in
case the server freed up. A drop of throughput at the held count (another
client arrived) probes 25% lower.

It is pure logic: the caller measures, :meth:`observe` answers the next
count.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AutoConcurrency:
    """The controller. ``start`` agents first, never more than ``ceiling``
    or fewer than ``floor``."""

    start: int
    ceiling: int
    floor: int = 1
    #: A step must deliver this share of proportional growth to count:
    #: doubling the agents must add at least half again the throughput.
    efficiency: float = 0.5
    #: Measurements at the held count between probes.
    probe_every: int = 10
    #: A held count whose throughput falls this far below its record probes
    #: lower.
    drop: float = 0.15
    phase: str = "grow"
    best_n: int = 0
    best_rate: float = 0.0
    _prev: tuple[int, float] | None = None
    _held: int = 0
    _probe_from: tuple[int, float] | None = None
    history: list[tuple[int, float, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.start = self._clamp(self.start)

    def _clamp(self, n: int) -> int:
        return max(self.floor, min(self.ceiling, n))

    def _paid(self, n0: int, r0: float, n1: int, r1: float) -> bool:
        """Did going from n0 to n1 agents pay its way?"""
        if r0 <= 0:
            return r1 > 0
        want = r0 * (1 + self.efficiency * (n1 / n0 - 1))
        return r1 >= want if n1 > n0 else r1 > r0 * (1 - self.efficiency * (1 - n1 / n0))

    def observe(self, n: int, rate: float) -> int:
        """Throughput ``rate`` was measured with ``n`` agents; the next count."""
        self.history.append((n, rate, self.phase))
        if rate > self.best_rate:
            self.best_n, self.best_rate = n, rate
        if self.phase == "grow":
            if self._prev is not None and not self._paid(*self._prev, n, rate):
                # The knee is behind us: hold the better of the last two.
                self.phase = "hold"
                self._held = 0
                pn, pr = self._prev
                return pn if pr >= rate else n
            self._prev = (n, rate)
            nxt = self._clamp(n * 2)
            if nxt == n:
                self.phase, self._held = "hold", 0
            return nxt
        if self.phase == "probe":
            n0, r0 = self._probe_from or (n, rate)
            self.phase, self._held, self._probe_from = "hold", 0, None
            return n if self._paid(n0, r0, n, rate) else n0
        # hold
        self._held += 1
        record = max((r for m, r, _ in self.history if m == n), default=rate)
        if rate < record * (1 - self.drop) and n > self.floor:
            self.phase, self._probe_from = "probe", (n, rate)
            return self._clamp(int(n * 0.75))
        if self._held >= self.probe_every and n < self.ceiling:
            self.phase, self._probe_from = "probe", (n, rate)
            return self._clamp(max(n + 1, int(n * 1.25)))
        return n
