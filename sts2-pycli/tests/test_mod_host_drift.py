"""The shipped mod's advisor session in the host, through the mirror (GH #2213).

The fast test hosts the built mod for a few seeded fights and replays every
message it sends through the advisor mirror: a desync of a kind no open issue
covers, an adapter error or an unanswered in-combat ``card_select`` fails it.
The #62 Silent deck must stay free of desyncs altogether (#2216-#2218 fixed
every one). The slow test sweeps every character over more seeds.

The mod compiles against the game's own ``sts2.dll`` (``sts2_binaries/``,
not in the repo), so a box without it skips these.
"""

from __future__ import annotations

import collections

import mod_host_drift as drift
import pytest
import sts2_client

pytestmark = pytest.mark.oracle


def _mod_dll():
    # One build per test: xdist workers share the build dir, so the fast
    # suite builds in exactly one test (the slow sweep runs in another tier).
    try:
        return drift.build_mod()
    except drift.ModUnavailable as ex:
        pytest.skip(f"mod not buildable here: {ex}")


def test_fixed_pick_desyncs_are_findings_again():
    # #2224 and #2226 are fixed: a pick desync fails the sweep again.
    assert drift.known_issue("after_pick:FromHand/TO_DISCARD:SURVIVOR $.deck.hand") is None
    assert drift.known_issue("after_pick:FromHand/TO_EXHAUST:BURNING_PACT $.deck.hand") is None
    assert drift.known_issue("no_pick $.player.energy") is None


def test_report_clean_only_without_new_kinds(monkeypatch):
    monkeypatch.setattr(drift, "KNOWN_KINDS", [("after_pick:FromHand/TO_EXHAUST:", 1)])
    rep = drift.DriftReport(sessions=1)
    rep.kinds["after_pick:FromHand/TO_EXHAUST:BURNING_PACT $.deck.hand"] += 1
    assert rep.clean
    assert rep.known == {1: 1}
    rep.kinds["no_pick $.player.energy"] += 1
    assert not rep.clean
    assert rep.unknown_kinds == {"no_pick $.player.energy": 1}


def _session(sc: drift.Scenario, mod_dll) -> tuple[list[dict], drift.DriftReport]:
    messages = drift.record_session(sc, mod_dll)
    return messages, drift.replay(messages, name=sc.name, card_select_sims=8)


def test_hosted_mod_sessions():
    mod_dll = _mod_dll()
    # The #62 shape: every desync of that report was fixed (#2216-#2218),
    # so this deck may have none at all.
    sc = drift.Scenario("Silent", "62-1", drift.SILENT_62_DECK, drift.SILENT_62_RELICS)
    messages, rep = _session(sc, mod_dll)
    kinds = collections.Counter(
        f"{m.get('type')}:{m.get('advice_for') or m.get('action') or ''}" for m in messages
    )
    # The session ran: the mod asked for advice and reported the plays.
    assert kinds["advice_request:combat_action"] >= 5, kinds
    assert kinds["human_action:card_play"] >= 3, kinds
    # The host reports its build (ReleaseInfo), not the mod's v0.107.1 fallback.
    versions = {m.get("game_version") for m in messages if m.get("type") == "advice_request"}
    assert versions == {sts2_client.GAME_VERSION}, versions
    assert rep.stats.get("seeds") == 1, rep.summary()
    assert rep.desyncs == 0, rep.summary()
    assert rep.clean, rep.summary()

    # Ironclad's pick cards: the host describes each open pick to the mod,
    # which asks for advice with its embedded board; the mirror answers it.
    _, rep = _session(drift.Scenario("Ironclad", "1"), mod_dll)
    assert rep.card_selects.get("answered", 0) >= 1, rep.summary()
    assert rep.desyncs == 0, rep.summary()
    assert rep.clean, rep.summary()

    # Human-style (GH #2212): enchanted copies, potions drunk at random,
    # picks in random click order.
    messages, rep = _session(drift.Scenario("Silent", "1", human=True), mod_dll)
    potions = [m for m in messages if m.get("type") == "human_action" and m.get("potion")]
    assert potions, "the driver drank a potion"
    assert rep.desyncs == 0, rep.summary()
    assert rep.clean, rep.summary()


@pytest.mark.slow
def test_sweep_every_character():
    mod_dll = _mod_dll()
    total = drift.sweep(
        drift.scenarios(list(drift.PICK_CARDS), seeds=3), mod_dll, card_select_sims=8
    )
    assert total.card_selects.get("answered", 0) > 0, total.summary()
    assert total.clean, total.summary()
