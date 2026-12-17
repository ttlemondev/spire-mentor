"""The agent-count controller (``concurrency.AutoConcurrency``) on synthetic
servers: it settles near the knee whatever the latency."""

from __future__ import annotations

import pytest
from concurrency import AutoConcurrency


def server(capacity: float, per_agent: float):
    """Decisions/s with n agents: each does ``per_agent`` until the server's
    ``capacity`` is used up (then they share it, plus a little overhead)."""

    def rate(n: int) -> float:
        demand = n * per_agent
        return (
            demand if demand <= capacity else capacity * (1 - 0.0005 * (n - capacity / per_agent))
        )

    return rate


def run(ctl: AutoConcurrency, rate, steps: int = 40) -> int:
    n = ctl.start
    for _ in range(steps):
        n = ctl.observe(n, rate(n))
    return n


@pytest.mark.parametrize(
    ("rtt_ms", "knee"),
    [(0, 750 * 0.043), (90, 750 * 0.120), (150, 750 * 0.180)],
)
def test_it_settles_near_the_knee_at_any_latency(rtt_ms, knee):
    per_agent = 1000 / (43 + rtt_ms * 0.85)  # decisions/s one agent does alone
    rate = server(750.0, per_agent)
    n = run(AutoConcurrency(start=4, ceiling=1000), rate)
    assert rate(n) >= 0.9 * 750
    assert n <= 2.2 * knee, (n, knee)


def test_the_ceiling_holds_when_the_client_is_the_limit():
    n = run(AutoConcurrency(start=4, ceiling=24), server(10_000.0, 8.0))
    assert n == 24


def test_a_full_server_stops_the_growth():
    """A gateway answering 429: added agents only wait, throughput is flat."""
    flat = lambda n: 8.0 * min(n, 20)  # noqa: E731
    n = run(AutoConcurrency(start=4, ceiling=500), flat)
    assert 16 <= n <= 40


def test_a_drop_at_the_held_count_probes_lower_and_keeps_what_pays():
    ctl = AutoConcurrency(start=4, ceiling=1000)
    rate = server(750.0, 8.0)
    n = run(ctl, rate, 12)
    held = n
    # Another client takes half the server: more agents no longer help.
    halved = server(375.0, 8.0)
    for _ in range(12):
        n = ctl.observe(n, halved(n))
    assert n < held
    assert halved(n) >= 0.9 * 375
